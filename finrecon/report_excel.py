"""Builds the Excel reconciliation report. Every derived number is a live formula:
change the as-of date or a threshold on Settings and the priorities, ranks,
aging and summary recalculate."""
from __future__ import annotations

from datetime import date, datetime
from pathlib import Path

from openpyxl import Workbook
from openpyxl.comments import Comment
from openpyxl.formatting.rule import CellIsRule, FormulaRule
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

from .dashboard_data import PRIORITY

FONT = "Arial"
BLUE = Font(name=FONT, color="0000FF")
GREEN = Font(name=FONT, color="008000")
BLACK = Font(name=FONT)
BOLD = Font(name=FONT, bold=True)
TITLE = Font(name=FONT, bold=True, size=14)
HEAD = Font(name=FONT, bold=True, color="FFFFFF")
HEAD_FILL = PatternFill("solid", fgColor="1F3A5F")
INPUT_FILL = PatternFill("solid", fgColor="FFFF00")
SUB = Font(name=FONT, italic=True, color="666666", size=9)
THIN = Border(bottom=Side(style="thin", color="D0D5DD"))
USD = '$#,##0.00;($#,##0.00);"-"'
INT = '#,##0;(#,##0);"-"'
DATE = "yyyy-mm-dd"
BUCKETS = ["0-7", "8-30", "31-60", "61+"]


def _header(ws, row: int, cols: list[str], widths: list[int] | None = None) -> None:
    for i, c in enumerate(cols, 1):
        cell = ws.cell(row=row, column=i, value=c)
        cell.font, cell.fill = HEAD, HEAD_FILL
        cell.alignment = Alignment(wrap_text=True, vertical="center")
    for i, w in enumerate(widths or [], 1):
        ws.column_dimensions[get_column_letter(i)].width = w
    ws.row_dimensions[row].height = 30


def _title(ws, text: str, sub: str) -> None:
    ws["A1"] = text
    ws["A1"].font = TITLE
    ws["A2"] = sub
    ws["A2"].font = SUB


def _d(v):
    if isinstance(v, (date, datetime)):
        return v if isinstance(v, date) else v.date()
    return date.fromisoformat(str(v)[:10]) if v else None


def build_workbook(path: Path, rec: list[dict], exc: list[dict], ctl, meta: dict, history: list[dict], as_of: date) -> None:
    wb = Workbook()
    readme = wb.active
    readme.title = "README"
    summary = wb.create_sheet("Summary")
    exs = wb.create_sheet("Exceptions")
    cts = wb.create_sheet("Control Totals")
    rcs = wb.create_sheet("Reconciliation")
    st = wb.create_sheet("Settings")
    lg = wb.create_sheet("Refresh Log")

    # ---------------- Settings (inputs) ----------------
    _title(st, "Settings", "Yellow cells are inputs. Change them and every sheet recalculates.")
    inputs = [("As-of date (reconciliation date)", as_of, DATE, "Ages are counted to this date. Source: FinRecon run setting RECON_AS_OF."),
              ("Age weight (days)", 30, "0", "Score = exposure x (1 + age / this). 30 means exposure counts double at 30 days. Analyst assumption."),
              ("High urgency: score at least ($)", 2500, USD, "Analyst assumption; tune to the team's materiality threshold."),
              ("Medium urgency: score at least ($)", 500, USD, "Analyst assumption.")]
    for i, (label, val, fmt, note) in enumerate(inputs, 3):
        st.cell(row=i, column=1, value=label).font = BLACK
        c = st.cell(row=i, column=2, value=val)
        c.font, c.fill, c.number_format = BLUE, INPUT_FILL, fmt
        c.comment = Comment(note, "FinRecon")
        st.cell(row=i, column=3, value=note).font = SUB
    st["A9"] = "Book-impact tier by status"
    st["A9"].font = BOLD
    _header(st, 10, ["Status", "Tier", "Why it matters"], [36, 14, 70])
    for i, (s, (t, why)) in enumerate(PRIORITY.items(), 11):
        st.cell(row=i, column=1, value=s).font = BLACK
        c = st.cell(row=i, column=2, value=t)
        c.font, c.fill = BLUE, INPUT_FILL
        st.cell(row=i, column=3, value=why).font = BLACK
    tier_last = 10 + len(PRIORITY)
    st.cell(row=tier_last + 2, column=1, value="Tier 1 = the books are wrong now; 2 = a correction is needed; 3 = a person must decide. "
            "Source: FinRecon controller queue (dashboard_data.PRIORITY).").font = SUB
    AS_OF, WEIGHT, HIGH, MED = "Settings!$B$3", "Settings!$B$4", "Settings!$B$5", "Settings!$B$6"
    TIER_S, TIER_T, TIER_W = (f"Settings!$A$11:$A${tier_last}", f"Settings!$B$11:$B${tier_last}",
                              f"Settings!$C$11:$C${tier_last}")

    # ---------------- Exceptions ----------------
    _title(exs, "Exception queue, prioritised", "Ordered by book-impact tier, then score = exposure x (1 + age / age weight). "
           "Blue = extracted data; black = formulas.")
    cols = ["Rank", "Tier", "Urgency", "Status", "Why it matters", "Record type", "Source ID", "Client", "Location",
            "Record date", "Amount ($)", "Difference ($)", "Exposure ($)", "Age (days)", "Age bucket", "Score ($)", "Reason"]
    _header(exs, 4, cols, [7, 6, 10, 22, 44, 15, 30, 24, 16, 12, 13, 13, 13, 9, 10, 13, 80])
    first, last = 5, 4 + len(exc)
    rng = lambda col: f"${col}${first}:${col}${last}"  # noqa: E731
    for r, x in enumerate(exc, first):
        data = {4: x["status"], 6: x["record_type"], 7: x["source_record_id"], 8: x["client"], 9: x["location"],
                10: _d(x["record_date"]), 11: (x["amount_cents"] or 0) / 100, 12: (x["diff_cents"] or 0) / 100,
                17: x["reason"]}
        for col, v in data.items():
            c = exs.cell(row=r, column=col, value=v)
            c.font = BLUE
        exs.cell(row=r, column=10).number_format = DATE
        for col in (11, 12, 13, 16):
            exs.cell(row=r, column=col).number_format = USD
        f = {1: f"=COUNTIF({rng('B')},\"<\"&B{r})+COUNTIFS({rng('B')},B{r},{rng('P')},\">\"&P{r})"
                f"+COUNTIFS($B${first}:B{r},B{r},$P${first}:P{r},P{r})",
             2: f"=INDEX({TIER_T},MATCH(D{r},{TIER_S},0))",
             3: f"=IF(P{r}>={HIGH},\"High\",IF(P{r}>={MED},\"Medium\",\"Low\"))",
             5: f"=INDEX({TIER_W},MATCH(D{r},{TIER_S},0))",
             13: f"=IF(D{r}=\"AMOUNT_MISMATCH\",ABS(L{r}),ABS(K{r}))",
             14: f"={AS_OF}-J{r}",
             15: f"=IF(N{r}<=7,\"0-7\",IF(N{r}<=30,\"8-30\",IF(N{r}<=60,\"31-60\",\"61+\")))",
             16: f"=ROUND(M{r}*(1+N{r}/{WEIGHT}),2)"}
        for col, v in f.items():
            exs.cell(row=r, column=col, value=v).font = BLACK
        exs.cell(row=r, column=14).number_format = "0"
        for col in range(1, 18):
            exs.cell(row=r, column=col).border = THIN
    exs.cell(row=last + 2, column=12, value="Total").font = BOLD
    exs.cell(row=last + 2, column=13, value=f"=SUM({rng('M')})").number_format = USD
    exs.cell(row=last + 2, column=13).font = BOLD
    exs.cell(row=last + 3, column=1, value="Exposure: the full amount, except AMOUNT_MISMATCH where only the difference is at stake. "
             "A DUPLICATE counts in full because the whole extra record must be reversed.").font = SUB
    exs.freeze_panes = "E5"
    exs.auto_filter.ref = f"A4:Q{last}"
    exs.conditional_formatting.add(f"C{first}:C{last}", CellIsRule(operator="equal", formula=['"High"'],
                                   fill=PatternFill("solid", fgColor="F8D7DA"), font=Font(name=FONT, bold=True, color="A4251C")))
    exs.conditional_formatting.add(f"C{first}:C{last}", CellIsRule(operator="equal", formula=['"Medium"'],
                                   fill=PatternFill("solid", fgColor="FDF3E1"), font=Font(name=FONT, color="8A5300")))
    exs.conditional_formatting.add(f"B{first}:B{last}", CellIsRule(operator="equal", formula=["1"],
                                   font=Font(name=FONT, bold=True, color="A4251C")))

    # ---------------- Reconciliation (all records) ----------------
    _title(rcs, "All reconciliation results", f"Run {meta['run_id']}: every in-scope record and how it was classified.")
    rcols = ["Record type", "Source", "Source ID", "Client", "Location", "Status", "Exception", "Match method",
             "Amount ($)", "Counterpart ($)", "Difference ($)", "Currency", "Record date", "Reason"]
    _header(rcs, 4, rcols, [15, 9, 30, 24, 16, 20, 10, 18, 13, 14, 13, 9, 12, 80])
    for r, x in enumerate(rec, 5):
        vals = [x["record_type"], x["source"], x["source_record_id"], x["client"], x["location"], x["status"],
                "Yes" if x["is_exception"] else "No", x["match_method"], (x["amount_cents"] or 0) / 100,
                None if x["counterpart_amount_cents"] is None else x["counterpart_amount_cents"] / 100,
                None if x["diff_cents"] is None else x["diff_cents"] / 100, x["currency"], _d(x["record_date"]), x["reason"]]
        for col, v in enumerate(vals, 1):
            c = rcs.cell(row=r, column=col, value=v)
            c.font = BLUE
            if col in (9, 10, 11):
                c.number_format = USD
            if col == 13:
                c.number_format = DATE
    rec_last = 4 + len(rec)
    rcs.freeze_panes = "D5"
    rcs.auto_filter.ref = f"A4:N{rec_last}"

    # ---------------- Control Totals ----------------
    _title(cts, "Control totals: source = loaded = report + excluded",
           "Source: counted from the API JSON files. Loaded: staging tables. Report: counted on the Reconciliation sheet by formula.")
    ccols = ["Entity", "Source file", "Source count", "Source ($)", "Loaded count", "Loaded ($)", "Report count",
             "Report ($)", "Excluded count", "Excluded ($)", "Source - loaded (count)", "Source - loaded ($)",
             "Loaded - report - excluded (count)", "Loaded - report - excluded ($)", "Result"]
    _header(cts, 4, ccols, [16, 36, 10, 15, 10, 15, 10, 15, 10, 13, 12, 13, 14, 15, 9])
    for r, c in enumerate(ctl, 5):
        cts.cell(row=r, column=1, value=c.entity).font = BLACK
        cts.cell(row=r, column=2, value=c.source_file).font = BLACK
        for col, v in ((3, c.source_n), (4, c.source_cents / 100), (5, c.loaded_n), (6, c.loaded_cents / 100),
                       (9, c.excluded_n), (10, c.excluded_cents / 100)):
            cts.cell(row=r, column=col, value=v).font = BLUE
        cts.cell(row=r, column=7, value=f"=COUNTIF(Reconciliation!$A$5:$A${rec_last},A{r})").font = GREEN
        cts.cell(row=r, column=8, value=f"=SUMIF(Reconciliation!$A$5:$A${rec_last},A{r},Reconciliation!$I$5:$I${rec_last})").font = GREEN
        for col, f in ((11, f"=C{r}-E{r}"), (12, f"=ROUND(D{r}-F{r},2)"), (13, f"=E{r}-G{r}-I{r}"),
                       (14, f"=ROUND(F{r}-H{r}-J{r},2)"),
                       (15, f"=IF(AND(K{r}=0,L{r}=0,M{r}=0,N{r}=0),\"PASS\",\"FAIL\")")):
            cts.cell(row=r, column=col, value=f).font = BLACK
        for col in (4, 6, 8, 10, 12, 14):
            cts.cell(row=r, column=col).number_format = USD
        for col in (3, 5, 7, 9, 11, 13):
            cts.cell(row=r, column=col).number_format = INT
    clast = 4 + len(ctl)
    tr = clast + 1
    cts.cell(row=tr, column=1, value="Total").font = BOLD
    for col in range(3, 15):
        L = get_column_letter(col)
        c = cts.cell(row=tr, column=col, value=f"=SUM({L}5:{L}{clast})")
        c.font, c.number_format = BOLD, (USD if col in (4, 6, 8, 10, 12, 14) else INT)
    cts.cell(row=tr, column=15, value=f"=IF(COUNTIF(O5:O{clast},\"PASS\")={len(ctl)},\"PASS\",\"FAIL\")").font = BOLD
    cts.cell(row=tr + 2, column=1, value="Excluded = records of customers outside the client registry (QuickBooks sandbox sample "
             "data). They are loaded and quality-checked but not reconciled.").font = SUB
    cts.cell(row=tr + 3, column=1, value="Stripe payments are succeeded PaymentIntents; QuickBooks amounts are TotalAmt. "
             "Amounts are compared per system and never added across systems.").font = SUB
    for rule_val, fill, color in (('"PASS"', "E8F3ED", "1D6B45"), ('"FAIL"', "FCEBEA", "A4251C")):
        cts.conditional_formatting.add(f"O5:O{tr}", CellIsRule(operator="equal", formula=[rule_val],
                                       fill=PatternFill("solid", fgColor=fill), font=Font(name=FONT, bold=True, color=color)))
    cts.freeze_panes = "C5"

    # ---------------- Summary ----------------
    _title(summary, "FinRecon reconciliation summary", f"QuickBooks Online vs Stripe sandbox · as of the date on Settings · run {meta['run_id']}")
    E = lambda col: f"Exceptions!${col}${first}:${col}${last}"  # noqa: E731
    kpis = [("Exception records", f"=COUNTA({E('D')})", INT),
            ("Total exposure ($)", f"=SUM({E('M')})", USD),
            ("Tier 1 exposure: books wrong now ($)", f"=SUMIF({E('B')},1,{E('M')})", USD),
            ("High-urgency exceptions", f"=COUNTIF({E('C')},\"High\")", INT),
            ("Oldest exception (days)", f"=MAX({E('N')})", "0"),
            ("Control totals passing", f"=COUNTIF('Control Totals'!$O$5:$O${clast},\"PASS\")&\" of \"&{len(ctl)}", "@"),
            ("Records reconciled (all statuses)", f"=COUNTA(Reconciliation!$A$5:$A${rec_last})", INT)]
    summary["A4"] = "Key figures"
    summary["A4"].font = BOLD
    for i, (label, f, fmt) in enumerate(kpis, 5):
        summary.cell(row=i, column=1, value=label).font = BLACK
        c = summary.cell(row=i, column=2, value=f)
        c.font, c.number_format = GREEN, fmt
        c.alignment = Alignment(horizontal="right")
    summary.conditional_formatting.add("B10", FormulaRule(formula=[f"COUNTIF('Control Totals'!$O$5:$O${clast},\"FAIL\")>0"],
                                       fill=PatternFill("solid", fgColor="FCEBEA"), font=Font(name=FONT, bold=True, color="A4251C")))

    r0 = 14
    summary.cell(row=r0 - 1, column=1, value="Exposure by tier and age ($)").font = BOLD
    _header(summary, r0, ["Tier"] + [f"{b} days" for b in BUCKETS] + ["Total", "Count"])
    for i, t in enumerate((1, 2, 3), r0 + 1):
        summary.cell(row=i, column=1, value=f"Tier {t}").font = BLACK
        for j, b in enumerate(BUCKETS, 2):
            c = summary.cell(row=i, column=j, value=f"=SUMIFS({E('M')},{E('B')},{t},{E('O')},\"{b}\")")
            c.font, c.number_format = GREEN, USD
        summary.cell(row=i, column=6, value=f"=SUM(B{i}:E{i})").number_format = USD
        summary.cell(row=i, column=7, value=f"=COUNTIF({E('B')},{t})").number_format = INT
    tot = r0 + 4
    summary.cell(row=tot, column=1, value="Total").font = BOLD
    for j in range(2, 8):
        L = get_column_letter(j)
        c = summary.cell(row=tot, column=j, value=f"=SUM({L}{r0 + 1}:{L}{r0 + 3})")
        c.font, c.number_format = BOLD, (INT if j == 7 else USD)
    summary.cell(row=tot + 1, column=1, value="Check: matrix total equals exception exposure").font = SUB
    summary.cell(row=tot + 1, column=6, value=f"=IF(ROUND(F{tot}-B6,2)=0,\"OK\",\"MISMATCH\")").font = BOLD

    r1 = tot + 4
    summary.cell(row=r1 - 1, column=1, value="Top 5 to work first").font = BOLD
    _header(summary, r1, ["Rank", "Status", "Client", "Location", "Exposure ($)", "Age (days)", "Score ($)", "Urgency"])
    for k in range(1, 6):
        r = r1 + k
        summary.cell(row=r, column=1, value=k)
        m = f"MATCH($A{r},{E('A')},0)"
        for col, src in ((2, "D"), (3, "H"), (4, "I"), (5, "M"), (6, "N"), (7, "P"), (8, "C")):
            c = summary.cell(row=r, column=col, value=f"=IFERROR(INDEX({E(src)},{m}),\"\")")
            c.font = GREEN
            if col in (5, 7):
                c.number_format = USD
    r2 = r1 + 8
    clients = sorted({x["client"] or "(no client)" for x in exc})
    summary.cell(row=r2 - 1, column=1, value="Exposure by client").font = BOLD
    _header(summary, r2, ["Client", "Exceptions", "Exposure ($)", "High urgency"])
    for i, cl in enumerate(clients, r2 + 1):
        summary.cell(row=i, column=1, value=cl).font = BLACK
        summary.cell(row=i, column=2, value=f"=COUNTIF({E('H')},A{i})").font = GREEN
        c = summary.cell(row=i, column=3, value=f"=SUMIF({E('H')},A{i},{E('M')})")
        c.font, c.number_format = GREEN, USD
        summary.cell(row=i, column=4, value=f"=COUNTIFS({E('H')},A{i},{E('C')},\"High\")").font = GREEN
    for col, w in zip("ABCDEFGH", (40, 18, 24, 16, 15, 12, 14, 11)):
        summary.column_dimensions[col].width = w

    # ---------------- Refresh log ----------------
    _title(lg, "Refresh log", "One row per run of `python -m finrecon.report_export` (newest last).")
    lcols = list(history[0].keys()) if history else list(meta.keys())
    _header(lg, 4, lcols, [22, 22, 12, 16, 16, 9, 11, 16, 15, 11])
    for r, h in enumerate(history, 5):
        for col, k in enumerate(lcols, 1):
            lg.cell(row=r, column=col, value=h.get(k)).font = BLUE

    # ---------------- README ----------------
    _title(readme, "FinRecon: QuickBooks Online vs Stripe reconciliation report",
           f"Refreshed {meta['refreshed_at']} · run {meta['run_id']} · snapshot {meta['snapshot']} ({meta['snapshot_sha256']})")
    lines = [
        ("What this is", "Every in-scope payment, refund and invoice from the QuickBooks Online and Stripe sandboxes, "
         "matched record by record. Sandbox data only; no real customer transactions."),
        ("Work order", "Summary > Top 5, then Exceptions in Rank order. Tier first (is the ledger wrong now?), "
         "then score, which grows with both money and age."),
        ("Score", "Exposure x (1 + age in days / age weight). With a 30-day weight a $1,000 item 30 days old "
         "scores $2,000, the same as a $2,000 item found today."),
        ("Urgency", "High at or above the High threshold on Settings, Medium at or above the Medium threshold, else Low."),
        ("Control totals", "Counts and amounts must agree three ways: the source API files, the loaded staging "
         "tables, and this report plus the records excluded as out of scope. Any difference turns the row FAIL."),
        ("Refresh", "Run `python -m finrecon.report_export` from the repository. It rebuilds the reconciliation from "
         "the snapshot, rewrites this workbook and the CSVs Power BI reads, appends to Refresh Log, and exits "
         "with an error if a control total fails."),
        ("Inputs", "Yellow cells on Settings (blue text). Blue text elsewhere is extracted data; black is a formula; "
         "green pulls from another sheet."),
    ]
    for i, (k, v) in enumerate(lines, 4):
        readme.cell(row=i, column=1, value=k).font = BOLD
        c = readme.cell(row=i, column=2, value=v)
        c.font, c.alignment = BLACK, Alignment(wrap_text=True, vertical="top")
        readme.row_dimensions[i].height = 45
    readme.column_dimensions["A"].width = 18
    readme.column_dimensions["B"].width = 110

    wb.active = 1
    path.parent.mkdir(parents=True, exist_ok=True)
    wb.save(path)
