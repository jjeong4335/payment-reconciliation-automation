"""Operational metrics for the pipeline, in Prometheus text format.

Everything here is computed from tables the pipeline already writes
(pipeline_runs, ingestion_runs, ingestion_checkpoints, data_status,
reconciliation_results) plus ingestion_metrics for real wall-clock timings.
Nothing new has to be kept in process memory, so the numbers survive a restart
and the Django web process can serve /metrics with its read-only role while the
pipeline runs as a separate one-shot job.

Six signals, each answering one operational question:

  Pipeline Success Rate   did the latest run's source pulls succeed?
  Data Freshness          how old is the newest validated data per source/scope?
  Ingestion Latency       how long did each pull take?
  Duplicate Rate          what share of reconciled records are duplicates?
  Missing Records         how many expected records never arrived, or exist
                          in one system but not the other?
  API Failure Rate        what share of API requests needed a retry or failed?

    python -m finrecon.monitoring          print the exposition text
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timezone

from .db import Database

DATA_STATUSES = ("VALIDATED", "ZERO_TRANSACTIONS", "NO_DATA", "INCOMPLETE", "STALE")
MISSING_STATUSES = ("MISSING_IN_QBO", "MISSING_IN_STRIPE")


@dataclass
class Metric:
    name: str
    kind: str           # gauge | counter
    help: str
    samples: list[tuple[dict[str, str], float]] = field(default_factory=list)

    def add(self, value: float, **labels: str) -> "Metric":
        self.samples.append((labels, float(value)))
        return self


def _ts(value: str | None) -> float | None:
    if not value:
        return None
    return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()


def latest_run(db: Database) -> dict | None:
    rows = db.query("SELECT * FROM pipeline_runs ORDER BY as_of DESC, run_no DESC LIMIT 1")
    return rows[0] if rows else None


def collect(db: Database) -> list[Metric]:
    """Read the pipeline tables and return every metric for the latest run."""
    run = latest_run(db)
    up = Metric("finrecon_up", "gauge", "1 if the metrics database is readable and has at least one pipeline run.")
    if run is None:
        return [up.add(0)]
    up.add(1)
    run_id = run["run_id"]
    out: list[Metric] = [up]

    out.append(Metric("finrecon_pipeline_last_run_info", "gauge",
                      "Latest pipeline run (value is always 1; details are labels).")
               .add(1, run_id=run_id, mode=str(run["mode"]), status=str(run["status"])))
    out.append(Metric("finrecon_pipeline_last_run_completed", "gauge",
                      "1 if the latest pipeline run reached status 'completed'.")
               .add(1 if run["status"] == "completed" else 0))
    out.append(Metric("finrecon_pipeline_last_run_as_of_timestamp_seconds", "gauge",
                      "Business as-of date of the latest run, as a Unix timestamp.")
               .add(datetime.combine(date.fromisoformat(str(run["as_of"])), datetime.min.time(),
                                     tzinfo=timezone.utc).timestamp()))

    # ---- 1. pipeline success rate -----------------------------------------
    by_status = {(r["source"], r["status"]): r["n"] for r in db.query(
        "SELECT source, status, COUNT(*) AS n FROM ingestion_runs WHERE run_id = ? GROUP BY source, status",
        (run_id,))}
    runs = Metric("finrecon_ingestion_runs", "gauge",
                  "Source pulls in the latest run, by outcome (succeeded | incomplete | failed).")
    rate = Metric("finrecon_pipeline_success_ratio", "gauge",
                  "Share of source pulls in the latest run that succeeded (0-1).")
    sources = sorted({s for s, _ in by_status})
    total_all = ok_all = 0
    for source in sources:
        counts = {st: by_status.get((source, st), 0) for st in ("succeeded", "incomplete", "failed")}
        for st, n in counts.items():
            runs.add(n, source=source, status=st)
        total = sum(counts.values())
        total_all += total
        ok_all += counts["succeeded"]
        rate.add(counts["succeeded"] / total if total else 1.0, source=source)
    rate.add(ok_all / total_all if total_all else 1.0, source="all")
    out += [runs, rate]

    # ---- 2. data freshness -------------------------------------------------
    last_ok = Metric("finrecon_data_last_success_timestamp_seconds", "gauge",
                     "Last successful sync per source and scope (Unix time). Freshness = time() - this.")
    lag = Metric("finrecon_data_validated_lag_days", "gauge",
                 "Days between the latest run's as-of date and the date data is validated through.")
    status = Metric("finrecon_data_status", "gauge",
                    "1 for the current data status of each source and scope.")
    as_of = date.fromisoformat(str(run["as_of"]))
    for r in db.query("SELECT source, scope, status, last_successful_sync, validated_through FROM data_status "
                      "ORDER BY source, scope"):
        status.add(1, source=r["source"], scope=r["scope"], status=r["status"])
        ts = _ts(r["last_successful_sync"])
        if ts is not None:
            last_ok.add(ts, source=r["source"], scope=r["scope"])
        if r["validated_through"]:
            lag.add((as_of - date.fromisoformat(str(r["validated_through"]))).days,
                    source=r["source"], scope=r["scope"])
        else:
            # never validated: report a large sentinel rather than omitting the
            # series, so a "no data ever" scope still trips the freshness alert
            lag.add(9999, source=r["source"], scope=r["scope"])
    counts = Metric("finrecon_data_status_scopes", "gauge", "Number of source scopes in each data status.")
    status_counts = {r["status"]: r["n"] for r in db.query(
        "SELECT status, COUNT(*) AS n FROM data_status GROUP BY status")}
    for st in DATA_STATUSES:
        counts.add(status_counts.get(st, 0), status=st)
    out += [last_ok, lag, status, counts]

    # ---- 3. ingestion latency ---------------------------------------------
    wall = Metric("finrecon_ingestion_duration_seconds", "gauge",
                  "Wall-clock time of each source pull in the latest run.")
    wall_max = Metric("finrecon_ingestion_duration_max_seconds", "gauge",
                      "Slowest single pull per source in the latest run.")
    wall_sum = Metric("finrecon_ingestion_duration_total_seconds", "gauge",
                      "Total wall-clock ingestion time per source in the latest run.")
    req = Metric("finrecon_api_requests", "gauge", "HTTP requests issued per source in the latest run.")
    retries = Metric("finrecon_api_retries", "gauge", "Retried HTTP requests per source in the latest run.")
    fail = Metric("finrecon_api_failed_pulls", "gauge",
                  "Source pulls that exhausted retries (API unreachable) in the latest run.")
    api_rate = Metric("finrecon_api_failure_ratio", "gauge",
                      "Share of HTTP requests in the latest run that failed and had to be retried "
                      "or were given up on (0-1).")
    per_source: dict[str, dict[str, float]] = {}
    for r in db.query("SELECT * FROM ingestion_metrics WHERE run_id = ? ORDER BY source, scope", (run_id,)):
        secs = r["wall_ms"] / 1000
        wall.add(secs, source=r["source"], scope=r["scope"])
        agg = per_source.setdefault(r["source"], {"max": 0.0, "sum": 0.0, "req": 0, "retry": 0, "fail": 0})
        agg["max"] = max(agg["max"], secs)
        agg["sum"] += secs
        agg["req"] += r["api_requests"]
        agg["retry"] += r["api_retries"]
        agg["fail"] += 1 if r["api_failed"] else 0
    tot_req = tot_bad = 0
    for source, a in sorted(per_source.items()):
        wall_max.add(a["max"], source=source)
        wall_sum.add(a["sum"], source=source)
        req.add(a["req"], source=source)
        retries.add(a["retry"], source=source)
        fail.add(a["fail"], source=source)
        # each retry means one request failed; a pull that gave up also had a
        # final failing request that was not retried
        bad = a["retry"] + a["fail"]
        api_rate.add(bad / a["req"] if a["req"] else 0.0, source=source)
        tot_req += a["req"]
        tot_bad += bad
    api_rate.add(tot_bad / tot_req if tot_req else 0.0, source="all")
    out += [wall, wall_max, wall_sum, req, retries, fail, api_rate]

    # ---- 4/5. duplicates and missing records ------------------------------
    recon = {r["status"]: r["n"] for r in db.query(
        "SELECT status, COUNT(*) AS n FROM reconciliation_results WHERE run_id = ? GROUP BY status", (run_id,))}
    recon_total = sum(recon.values())
    rec = Metric("finrecon_reconciliation_records", "gauge",
                 "Reconciled records in the latest run, by reconciliation status.")
    for st, n in sorted(recon.items()):
        rec.add(n, status=st)
    exc = Metric("finrecon_reconciliation_exceptions", "gauge",
                 "Records in the latest run that need human attention.")
    exc.add(db.scalar("SELECT COUNT(*) FROM reconciliation_results WHERE run_id = ? AND is_exception",
                      (run_id,)) or 0)
    dup = Metric("finrecon_duplicate_ratio", "gauge",
                 "Share of reconciled records flagged DUPLICATE in the latest run (0-1).")
    dup.add(recon.get("DUPLICATE", 0) / recon_total if recon_total else 0.0)
    dup_rows = Metric("finrecon_source_duplicate_rows_checks_failed", "gauge",
                      "Source scopes whose pull returned repeated rows across pages (de-duplicated on load).")
    dup_rows.add(db.scalar("SELECT COUNT(*) FROM data_quality_results WHERE run_id = ? "
                           "AND check_name = 'duplicate_external_ids' AND NOT passed", (run_id,)) or 0)
    missing = Metric("finrecon_missing_records", "gauge",
                     "Records missing in the latest run: 'ingestion' = expected minus received from the "
                     "source API; 'reconciliation' = present in one system but not the other.")
    gap = db.scalar("SELECT COALESCE(SUM(records_expected - records_received), 0) FROM ingestion_runs "
                    "WHERE run_id = ? AND records_expected IS NOT NULL AND records_received IS NOT NULL",
                    (run_id,)) or 0
    missing.add(gap, kind="ingestion")
    missing.add(sum(recon.get(s, 0) for s in MISSING_STATUSES), kind="reconciliation")
    out += [rec, exc, dup, dup_rows, missing]

    # ---- control totals ----------------------------------------------------
    ev = db.query("SELECT outcome, COUNT(*) AS n FROM evaluation_results WHERE run_id = ? GROUP BY outcome",
                  (run_id,))
    if ev:
        m = Metric("finrecon_ground_truth_items", "gauge",
                   "Ground-truth evaluation items in the latest run, by outcome.")
        for r in ev:
            m.add(r["n"], outcome=r["outcome"])
        out.append(m)
    return out


def _escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


def render(metrics: list[Metric]) -> str:
    """Prometheus text exposition format 0.0.4."""
    lines: list[str] = []
    for m in metrics:
        lines.append(f"# HELP {m.name} {m.help}")
        lines.append(f"# TYPE {m.name} {m.kind}")
        for labels, value in m.samples:
            lab = ",".join(f'{k}="{_escape(str(v))}"' for k, v in labels.items())
            num = repr(value) if value != int(value) else str(int(value))
            lines.append(f"{m.name}{{{lab}}} {num}" if lab else f"{m.name} {num}")
    return "\n".join(lines) + "\n"


def main() -> None:
    from .config import get_settings

    print(render(collect(Database(get_settings().database_url))), end="")


if __name__ == "__main__":
    main()
