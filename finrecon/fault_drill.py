"""Fault drill: run one more ingestion with injected failures, to prove alerts fire.

    python -m finrecon.fault_drill qbo-outage      QBO API refuses every connection
    python -m finrecon.fault_drill stripe-outage   Stripe API returns HTTP 503 on every request
    python -m finrecon.fault_drill ad-outage       every ad-platform location returns 503
    python -m finrecon.fault_drill stale           no new run for STALE_DAYS days (default 4):
                                                   a run at a later as-of with every source down

Each drill appends a run (run_no = last + 1) to the current database and then
re-runs reconciliation, exactly as the scheduled job would. Nothing is mocked
inside the pipeline: the failures enter at the transport layer, below the
retry logic, so retries, NO_DATA/STALE status and run records are produced by
the real code paths. Afterwards `/metrics` reports the failure and the
Prometheus alert rules in monitoring/alerts.yml fire.
"""
from __future__ import annotations

import argparse
from datetime import date, timedelta

from .config import get_settings
from .db import Database
from .http import Response, TransportError
from .ingestion.runner import IngestionRunner, build_sources
from .pipeline import reconcile_all


class Refused:
    """Transport that behaves like a host refusing connections."""

    def request(self, *a, **k) -> Response:
        raise TransportError("injected fault: connection refused")


class Unavailable:
    """Transport that answers every request with HTTP 503."""

    def request(self, *a, **k) -> Response:
        return Response(503, {"error": "injected fault: service unavailable"}, {"Retry-After": "0"}, "")


def run_drill(kind: str, db: Database | None = None, settings=None, stale_days: int = 4) -> dict:
    settings = settings or get_settings()
    db = db or Database(settings.database_url)
    last = db.query("SELECT run_no, as_of FROM pipeline_runs ORDER BY as_of DESC, run_no DESC LIMIT 1")
    if not last:
        raise SystemExit("no pipeline run yet: run `python -m finrecon.pipeline demo` first")
    run_no = last[0]["run_no"] + 1
    as_of = date.fromisoformat(str(last[0]["as_of"]))
    if kind == "stale":
        as_of += timedelta(days=stale_days)
    sources = build_sources(settings, as_of, run_no, sleep=lambda _s: None)
    if kind in ("qbo-outage", "stale"):
        sources.qbo.transport = Refused()
    if kind in ("stripe-outage", "stale"):
        sources.stripe.transport = Unavailable()
    if kind in ("ad-outage", "stale"):
        sources.ad.transport = Unavailable()
    runner = IngestionRunner(db, settings, sources, run_no, as_of)
    summary = runner.run()
    reconcile_all(db, settings, runner.run_id)
    return {"run_id": runner.run_id, "summary": summary}


def main(argv=None) -> None:
    p = argparse.ArgumentParser(prog="finrecon.fault_drill")
    p.add_argument("kind", choices=["qbo-outage", "stripe-outage", "ad-outage", "stale"])
    p.add_argument("--stale-days", type=int, default=4)
    args = p.parse_args(argv)
    out = run_drill(args.kind, stale_days=args.stale_days)
    print(f"fault drill '{args.kind}' recorded as {out['run_id']}")


if __name__ == "__main__":
    main()
