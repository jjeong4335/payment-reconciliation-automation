"""Excel / Power BI report export: priorities, control totals and the files it writes."""
import csv
from datetime import date

import pytest

from finrecon import report_export as R
from finrecon.report_powerbi import TABLES


@pytest.fixture(scope="module")
def built(tmp_path_factory):
    out = tmp_path_factory.mktemp("reports")
    assert R.main(["--out", str(out)]) == 0
    return out


def test_controls_tie_source_loaded_and_report(built):
    rows = list(csv.DictReader((built / "data" / "control_totals.csv").open()))
    assert {r["entity"] for r in rows} == {"invoice", "qbo_payment", "qbo_refund", "stripe_payment", "stripe_refund"}
    for r in rows:
        n = {k: int(v) for k, v in r.items() if k.endswith(("_n", "_cents"))}
        assert n["source_n"] == n["loaded_n"] == n["report_n"] + n["excluded_n"], r
        assert n["source_cents"] == n["loaded_cents"] == n["report_cents"] + n["excluded_cents"], r
        assert r["passed"] == "True"


def test_a_changed_staging_amount_fails_the_control(tmp_path):
    from finrecon.verify_live import run_offline
    db, run_id, _ = run_offline(R.DEFAULT_FIXTURES, tmp_path)
    assert all(c.passed for c in R.controls(db, run_id, R.DEFAULT_FIXTURES))
    victim = db.query("SELECT payment_id FROM stripe_payments LIMIT 1")[0]["payment_id"]
    db.execute("UPDATE stripe_payments SET amount_cents = amount_cents + 1 WHERE payment_id = ?", (victim,))
    failed = [c.entity for c in R.controls(db, run_id, R.DEFAULT_FIXTURES) if not c.passed]
    assert failed == ["stripe_payment"]


def test_priority_orders_by_tier_then_money_and_age():
    base = dict(is_exception=1, diff_cents=0, source_record_id="x")
    rows = [base | dict(status="NEEDS_REVIEW", amount_cents=900_000, record_date="2026-11-29", source_record_id="a"),
            base | dict(status="MISSING_IN_QBO", amount_cents=10_000, record_date="2026-11-29", source_record_id="b"),
            base | dict(status="DUPLICATE", amount_cents=100_000, record_date="2026-10-01", source_record_id="c"),
            base | dict(status="DUPLICATE", amount_cents=150_000, record_date="2026-11-29", source_record_id="d"),
            base | dict(status="AMOUNT_MISMATCH", amount_cents=500_000, diff_cents=-4_500, record_date="2026-11-29",
                        source_record_id="e")]
    out = R.prioritise(rows, date(2026, 11, 30))
    assert [x["source_record_id"] for x in out] == ["b", "c", "d", "e", "a"]   # tier 1 first, then score
    c = next(x for x in out if x["source_record_id"] == "c")
    assert c["age_days"] == 60 and c["bucket"] == "31-60" and c["score"] == 3000.0 and c["urgency"] == "High"
    e = next(x for x in out if x["source_record_id"] == "e")
    assert e["exposure"] == 45.0          # a mismatch only puts the difference at stake


def test_excel_and_powerbi_files_are_written(built):
    from openpyxl import load_workbook
    wb = load_workbook(built / "FinRecon_Reconciliation.xlsx")
    assert wb.sheetnames == ["README", "Summary", "Exceptions", "Control Totals", "Reconciliation", "Settings", "Refresh Log"]
    assert str(wb["Exceptions"]["P5"].value).startswith("=ROUND(")          # live formulas, not pasted values
    assert str(wb["Control Totals"]["G5"].value).startswith("=COUNTIF(Reconciliation!")
    pb = built / "powerbi"
    assert (pb / "FinRecon.pbip").exists() and (pb / "FinRecon.Report" / "report.json").exists()
    for t, (file, cols) in TABLES.items():
        header = next(csv.reader((built / "data" / file).open()))
        assert header == [c for c, _ in cols], t      # the model's columns match the CSVs it loads
        assert (pb / "FinRecon.SemanticModel" / "definition" / "tables" / f"{t}.tmdl").exists()


def test_refresh_log_appends(built):
    assert R.main(["--out", str(built)]) == 0
    rows = list(csv.DictReader((built / "data" / "refresh_log.csv").open()))
    assert len(rows) == 2 and rows[0]["snapshot_sha256"] == rows[1]["snapshot_sha256"]


def test_failed_controls_leave_the_published_report_untouched(built, monkeypatch):
    files = [built / "FinRecon_Reconciliation.xlsx", built / "data" / "exceptions.csv",
             built / "data" / "control_totals.csv", built / "data" / "refresh_log.csv"]
    before = {p: p.read_bytes() for p in files}
    real = R.controls

    def broken(db, run_id, fx):
        out = real(db, run_id, fx)
        out[0].loaded_cents += 1          # one cent lost between the source and the staging table
        return out

    monkeypatch.setattr(R, "controls", broken)
    assert R.main(["--out", str(built)]) == 1
    assert all(p.read_bytes() == before[p] for p in files)       # nothing published
    failed = sorted((built / "build").glob("failed-*"))
    assert failed and (failed[-1] / "data" / "control_totals.csv").exists()
    assert "False" in (failed[-1] / "data" / "control_totals.csv").read_text()
