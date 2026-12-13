"""Reconciliation report for Excel and Power BI, with control totals.

    python -m finrecon.report_export                       # captured sandbox snapshot
    python -m finrecon.report_export --fixtures <dir>      # another capture

Each run rebuilds the reconciliation from the snapshot in a scratch SQLite
database, then writes:

  reporting/data/*.csv                    tables Power BI loads (refresh picks up new files)
  reporting/FinRecon_Reconciliation.xlsx  the Excel report (live formulas)
  reporting/data/refresh_log.csv          one line per run, appended

Control totals are taken three independent ways and must agree:
  source  : counted and summed straight from the API JSON files
  loaded  : counted and summed in the staging tables after normalisation
  report  : records in the reconciliation output + records excluded from it
             (customers outside the client registry)
Outputs are written to reporting/build/staged first and moved over the
published files only when every control passes. If one fails, the published
report is left untouched, the staged files are kept under
reporting/build/failed-<time>/ for diagnosis, and the run exits 1.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
import shutil
import sys
from dataclasses import dataclass
from datetime import date, datetime, timezone
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

from .config import ROOT
from .dashboard_data import PRIORITY

DEFAULT_FIXTURES = ROOT / "fixtures" / "live_snapshot"
OUT = ROOT / "reporting"
AGE_WEIGHT_DAYS = 30          # exposure counts double after 30 days, triple after 60
HIGH_SCORE = 2500             # urgency thresholds on the score, in dollars
MEDIUM_SCORE = 500
BUCKETS = ["0-7", "8-30", "31-60", "61+"]


def cents(x) -> int:
    return int((Decimal(str(x)) * 100).to_integral_value())


@dataclass
class Control:
    entity: str
    source_file: str
    source_n: int
    source_cents: int
    loaded_n: int
    loaded_cents: int
    report_n: int
    report_cents: int
    excluded_n: int
    excluded_cents: int

    @property
    def passed(self) -> bool:
        return (self.source_n == self.loaded_n and self.source_cents == self.loaded_cents
                and self.loaded_n == self.report_n + self.excluded_n
                and self.loaded_cents == self.report_cents + self.excluded_cents)


def source_totals(fx: Path) -> dict[str, tuple[str, int, int]]:
    """Straight from the API files, without any project code."""
    load = lambda p: json.loads((fx / p).read_text())  # noqa: E731
    pis = [p for p in load("stripe/payment_intents.json") if p["status"] == "succeeded"]
    refunds = [r for r in load("stripe/refunds.json") if r.get("status", "succeeded") == "succeeded"]
    out = {}
    for entity, path, rows, amt in (
        ("invoice", "qbo/Invoice.json", load("qbo/Invoice.json"), lambda r: cents(r["TotalAmt"])),
        ("qbo_payment", "qbo/Payment.json", load("qbo/Payment.json"), lambda r: cents(r["TotalAmt"])),
        ("qbo_refund", "qbo/RefundReceipt.json", load("qbo/RefundReceipt.json"), lambda r: cents(r["TotalAmt"])),
        ("stripe_payment", "stripe/payment_intents.json (succeeded)", pis, lambda r: int(r["amount"])),
        ("stripe_refund", "stripe/refunds.json (succeeded)", refunds, lambda r: int(r["amount"])),
    ):
        out[entity] = (path, len(rows), sum(amt(r) for r in rows))
    return out


LOADED = {"invoice": ("invoices", "total_cents"), "qbo_payment": ("qbo_payments", "total_cents"),
          "qbo_refund": ("qbo_refunds", "total_cents"), "stripe_payment": ("stripe_payments", "amount_cents"),
          "stripe_refund": ("stripe_refunds", "amount_cents")}


def controls(db, run_id: str, fx: Path) -> list[Control]:
    src = source_totals(fx)
    out = []
    for entity, (table, col) in LOADED.items():
        loaded = db.query(f"SELECT COUNT(*) AS n, COALESCE(SUM({col}), 0) AS s, "
                          f"SUM(CASE WHEN client_id IS NULL THEN 1 ELSE 0 END) AS xn, "
                          f"COALESCE(SUM(CASE WHEN client_id IS NULL THEN {col} ELSE 0 END), 0) AS xs FROM {table}")[0]
        rep = db.query("SELECT COUNT(*) AS n, COALESCE(SUM(amount_cents), 0) AS s FROM reconciliation_results "
                       "WHERE run_id = ? AND record_type = ?", (run_id, entity))[0]
        path, sn, ss = src[entity]
        out.append(Control(entity, path, sn, ss, int(loaded["n"]), int(loaded["s"]), int(rep["n"]), int(rep["s"]),
                           int(loaded["xn"] or 0), int(loaded["xs"] or 0)))
    return out


def reconciliation_rows(db, run_id: str) -> list[dict]:
    rows = db.query(
        "SELECT r.*, c.name AS client, l.name AS location FROM reconciliation_results r "
        "LEFT JOIN clients c ON c.client_id = r.client_id LEFT JOIN locations l ON l.location_id = r.location_id "
        "WHERE r.run_id = ? ORDER BY r.record_type, r.record_date, r.source_record_id", (run_id,))
    return [dict(r) | {"is_exception": int(bool(r["is_exception"]))} for r in rows]


def exposure(r: dict) -> int:
    if r["status"] == "AMOUNT_MISMATCH":
        return abs(int(r["diff_cents"] or 0))
    return abs(int(r["amount_cents"] or 0))


def prioritise(rows: list[dict], as_of: date) -> list[dict]:
    """Python twin of the Excel and DAX formulas; used to check them."""
    out = []
    for r in rows:
        if not r["is_exception"]:
            continue
        tier, why = PRIORITY[r["status"]]
        d = r["record_date"]
        d = d if isinstance(d, date) else date.fromisoformat(str(d)[:10])
        age = (as_of - d).days
        exp = exposure(r) / 100
        # Excel's ROUND is half away from zero; Python's round() is half to even
        score = float((Decimal(exposure(r)) / 100 * (1 + Decimal(age) / AGE_WEIGHT_DAYS)).quantize(Decimal("0.01"), ROUND_HALF_UP))
        urgency = "High" if score >= HIGH_SCORE else "Medium" if score >= MEDIUM_SCORE else "Low"
        bucket = "0-7" if age <= 7 else "8-30" if age <= 30 else "31-60" if age <= 60 else "61+"
        out.append({**r, "tier": tier, "why_it_matters": why, "age_days": age, "bucket": bucket,
                    "exposure": exp, "score": score, "urgency": urgency, "record_date": d})
    out.sort(key=lambda x: (x["tier"], -x["score"], x["source_record_id"]))
    for i, x in enumerate(out, 1):
        x["rank"] = i
    return out


def write_csv(path: Path, rows: list[dict], cols: list[str]) -> None:
    with path.open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=cols, extrasaction="ignore")
        w.writeheader()
        for r in rows:
            w.writerow({c: r.get(c) for c in cols})


def snapshot_hash(fx: Path) -> str:
    h = hashlib.sha256()
    for p in sorted(fx.rglob("*.json")):
        h.update(p.relative_to(fx).as_posix().encode())
        h.update(p.read_bytes())
    return h.hexdigest()[:12]


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--fixtures", type=Path, default=DEFAULT_FIXTURES)
    ap.add_argument("--out", type=Path, default=OUT)
    a = ap.parse_args(argv)
    from .verify_live import run_offline

    work = a.out / "build"
    work.mkdir(parents=True, exist_ok=True)
    (work / "verify.db").unlink(missing_ok=True)
    db, run_id, ev = run_offline(a.fixtures, work)
    from .config import get_settings
    as_of = get_settings().recon_as_of
    rec = reconciliation_rows(db, run_id)
    exc = prioritise(rec, as_of)
    ctl = controls(db, run_id, a.fixtures)
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    meta = {"refreshed_at": stamp, "run_id": run_id, "as_of": as_of.isoformat(), "snapshot": a.fixtures.name,
            "snapshot_sha256": snapshot_hash(a.fixtures), "records": len(rec), "exceptions": len(exc),
            "controls_passed": sum(c.passed for c in ctl), "controls_total": len(ctl),
            "scenarios": f"{ev['scenarios_passed']}/{ev['scenarios_total']}"}

    print(f"run {run_id}, as of {as_of}: {len(rec)} records, {len(exc)} exceptions")
    for c in ctl:
        print(f"  {c.entity:<15} source {c.source_n:>3} / ${c.source_cents / 100:>12,.2f}   loaded {c.loaded_n:>3}   "
              f"report {c.report_n:>3} + excluded {c.excluded_n:>3}   {'PASS' if c.passed else 'FAIL'}")

    # Everything is written to a staging folder first. Only when every control
    # passes are the files moved over the published ones, so a failed refresh
    # never leaves Excel or Power BI reading numbers that do not tie out.
    staged = work / "staged"
    shutil.rmtree(staged, ignore_errors=True)
    published_log = a.out / "data" / "refresh_log.csv"
    write_outputs(staged, rec, exc, ctl, meta, as_of, published_log)
    if not all(c.passed for c in ctl):
        failed = work / f"failed-{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}"
        shutil.move(str(staged), failed)
        print(f"CONTROL TOTALS FAILED: published report left unchanged. Diagnostics: {failed}")
        return 1
    publish(staged, a.out)
    print(f"Published {a.out / 'FinRecon_Reconciliation.xlsx'}\n          {a.out / 'powerbi' / 'FinRecon.pbip'}\n"
          f"          {a.out / 'data'}/*.csv")
    return 0


def write_outputs(out: Path, rec, exc, ctl, meta, as_of, published_log: Path) -> None:
    data = out / "data"
    data.mkdir(parents=True, exist_ok=True)
    rcols = ["record_type", "source", "source_record_id", "client", "location", "status", "is_exception",
             "match_method", "amount_cents", "counterpart_amount_cents", "diff_cents", "currency", "record_date", "reason"]
    write_csv(data / "reconciliation.csv", rec, rcols)
    write_csv(data / "exceptions.csv", exc, ["rank", "tier", "status", "why_it_matters", "record_type", "source_record_id",
                                             "client", "location", "record_date", "amount_cents", "diff_cents",
                                             "age_days", "bucket", "exposure", "score", "urgency", "reason"])
    write_csv(data / "status_tier.csv", [{"status": s, "tier": t, "why_it_matters": w} for s, (t, w) in PRIORITY.items()],
              ["status", "tier", "why_it_matters"])
    write_csv(data / "control_totals.csv", [c.__dict__ | {"passed": c.passed} for c in ctl],
              list(Control.__dataclass_fields__) + ["passed"])
    write_csv(data / "settings.csv", [{"as_of": as_of.isoformat(), "age_weight_days": AGE_WEIGHT_DAYS,
                                       "high_score": HIGH_SCORE, "medium_score": MEDIUM_SCORE}],
              ["as_of", "age_weight_days", "high_score", "medium_score"])
    log = data / "refresh_log.csv"
    if published_log.exists():
        shutil.copy(published_log, log)
    new = not log.exists()
    with log.open("a", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(meta))
        if new:
            w.writeheader()
        w.writerow(meta)
    history = list(csv.DictReader(log.open()))
    from .report_excel import build_workbook
    build_workbook(out / "FinRecon_Reconciliation.xlsx", rec, exc, ctl, meta, history, as_of)
    from .report_powerbi import write as write_pbip
    write_pbip(out / "powerbi")


def publish(staged: Path, out: Path) -> None:
    """Move each staged file over its published twin (os.replace is atomic per file)."""
    for src in sorted(p for p in staged.rglob("*") if p.is_file()):
        dst = out / src.relative_to(staged)
        dst.parent.mkdir(parents=True, exist_ok=True)
        os.replace(src, dst)
    shutil.rmtree(staged, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
