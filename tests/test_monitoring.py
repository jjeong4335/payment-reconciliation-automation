"""Operational metrics (/metrics) and the fault drills that should trip the alerts."""
import os
import re
from pathlib import Path

import pytest

from finrecon import monitoring
from finrecon.fault_drill import run_drill

ROOT = Path(__file__).resolve().parent.parent


def values(db) -> dict[tuple, float]:
    """{(metric name, frozenset of labels): value}, via the official parser."""
    parser = pytest.importorskip("prometheus_client.parser")
    text = monitoring.render(monitoring.collect(db))
    out = {}
    for family in parser.text_string_to_metric_families(text):
        for s in family.samples:
            out[(s.name, frozenset(s.labels.items()))] = s.value
    return out


def v(vals, name, **labels):
    return vals[(name, frozenset(labels.items()))]


def test_demo_metrics_match_the_known_scenarios(demo):
    db, _, _ = demo
    vals = values(db)
    assert v(vals, "finrecon_up") == 1
    assert v(vals, "finrecon_pipeline_last_run_completed") == 1
    # run 2: 15 ad locations, of which Paterson and Astoria fail and two are incomplete
    assert v(vals, "finrecon_ingestion_runs", source="ad_platform", status="succeeded") == 11
    assert v(vals, "finrecon_ingestion_runs", source="ad_platform", status="failed") == 2
    assert v(vals, "finrecon_ingestion_runs", source="ad_platform", status="incomplete") == 2
    assert v(vals, "finrecon_pipeline_success_ratio", source="ad_platform") == pytest.approx(11 / 15)
    assert v(vals, "finrecon_pipeline_success_ratio", source="qbo") == 1
    assert v(vals, "finrecon_pipeline_success_ratio", source="all") == pytest.approx(13 / 17)
    # the two incomplete extracts are 8 records short
    assert v(vals, "finrecon_missing_records", kind="ingestion") == 8
    assert v(vals, "finrecon_missing_records", kind="reconciliation") == 2  # MISSING_IN_QBO + MISSING_IN_STRIPE
    total = sum(val for (n, _), val in vals.items() if n == "finrecon_reconciliation_records")
    assert v(vals, "finrecon_duplicate_ratio") == pytest.approx(2 / total)
    assert v(vals, "finrecon_data_status_scopes", status="NO_DATA") == 1
    assert v(vals, "finrecon_data_validated_lag_days", source="ad_platform", scope="harbor/astoria") == 5
    assert v(vals, "finrecon_data_validated_lag_days", source="ad_platform", scope="sunbeam/paterson") == 9999
    assert v(vals, "finrecon_data_validated_lag_days", source="qbo", scope="company") == 0
    assert v(vals, "finrecon_ground_truth_items", outcome="correct") == 226
    # every failed ad pull exhausted its retries, so failures > 0 but QBO and Stripe are clean
    assert v(vals, "finrecon_api_failure_ratio", source="ad_platform") > 0
    assert v(vals, "finrecon_api_failure_ratio", source="qbo") == 0
    assert v(vals, "finrecon_ingestion_duration_max_seconds", source="qbo") >= 0


def test_empty_database_reports_down(tmp_path):
    from finrecon.db import Database

    db = Database(f"sqlite:///{tmp_path / 'empty.db'}")
    db.init_schema()
    assert monitoring.render(monitoring.collect(db)).strip().endswith("finrecon_up 0")


@pytest.mark.parametrize("kind,source", [("qbo-outage", "qbo"), ("stripe-outage", "stripe")])
def test_outage_drill_drives_source_to_zero(fresh_demo, kind, source):
    db, settings, _ = fresh_demo
    out = run_drill(kind, db, settings)
    assert out["run_id"].startswith("run-03-")
    vals = values(db)
    assert v(vals, "finrecon_pipeline_success_ratio", source=source) == 0
    assert v(vals, "finrecon_api_failed_pulls", source=source) == 1
    assert v(vals, "finrecon_api_failure_ratio", source=source) == 1  # every request failed
    # the outage is reported as STALE (last good data kept), never as fresh data
    assert v(vals, "finrecon_data_status", source=source,
             scope="company" if source == "qbo" else "account", status="STALE") == 1


def test_stale_drill_puts_every_scope_behind(fresh_demo):
    db, settings, _ = fresh_demo
    run_drill("stale", db, settings, stale_days=4)
    vals = values(db)
    lags = {dict(lbl)["scope"]: val for (n, lbl), val in vals.items() if n == "finrecon_data_validated_lag_days"}
    assert lags and all(val > 2 for val in lags.values())   # FinReconDataStale threshold
    assert v(vals, "finrecon_pipeline_success_ratio", source="all") == 0


def test_alert_rules_only_use_metrics_we_emit(demo):
    """Catches a renamed metric silently disabling an alert."""
    yaml = pytest.importorskip("yaml")
    db, _, _ = demo
    emitted = {name for name, _ in values(db)} | {"up"}
    rules = yaml.safe_load((ROOT / "monitoring" / "alerts.yml").read_text())
    used = set()
    for group in rules["groups"]:
        for rule in group["rules"]:
            used |= set(re.findall(r"\b(finrecon_[a-z_]+|up)\b", rule["expr"]))
    assert used and used <= emitted, used - emitted


def test_grafana_dashboard_queries_only_known_metrics(demo):
    import json

    db, _, _ = demo
    emitted = {name for name, _ in values(db)}
    dash = json.loads((ROOT / "monitoring" / "grafana" / "dashboards" / "finrecon-ops.json").read_text())
    used = {m for p in dash["panels"] for t in p["targets"] for m in re.findall(r"finrecon_[a-z_]+", t["expr"])}
    assert used and used <= emitted, used - emitted


def test_metrics_endpoint(demo, monkeypatch):
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "webapp.settings")
    django = pytest.importorskip("django")
    django.setup()
    from django.test import Client

    from webapp import views

    _, settings, _ = demo
    monkeypatch.setenv("DATABASE_URL", settings.database_url)
    views.reset_db()
    try:
        r = Client().get("/metrics")
        assert r.status_code == 200
        assert r["Content-Type"].startswith("text/plain; version=0.0.4")
        assert b"finrecon_pipeline_success_ratio" in r.content
    finally:
        views.reset_db()
