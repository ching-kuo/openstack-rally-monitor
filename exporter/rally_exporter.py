#!/usr/bin/env python3
"""
Rally OpenStack Prometheus Exporter
====================================
Exposes Rally test results as Prometheus metrics.
Reads JSON results from the /results directory and serves metrics on :9101.
"""

import json
import os
import time
from datetime import datetime, timedelta, timezone

from flask import Flask, Response, jsonify
from prometheus_client import (
    Counter,
    Gauge,
    generate_latest,
    CONTENT_TYPE_LATEST,
)

from announcement_metrics import apply_announcement_metrics
from health_metrics import apply_health_metrics
from metrics_common import SCHEDULE_INTERVAL_SECONDS, registry

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------
RESULTS_DIR = os.environ.get("RESULTS_DIR", "/results")
EXPORTER_PORT = int(os.environ.get("EXPORTER_PORT", 9101))
READY_MAX_AGE_MINUTES = int(os.environ.get("READY_MAX_AGE_MINUTES", 480))


app = Flask(__name__)

# ---------------------------------------------------------------------------
# Prometheus Metrics (the API health and announcement gauges live in
# health_metrics.py and announcement_metrics.py, on the same registry)
# ---------------------------------------------------------------------------

rally_task_success = Gauge(
    "rally_task_success",
    "Whether the Rally task passed (1) or failed (0)",
    ["service", "scenario"],
    registry=registry,
)

rally_task_duration_seconds = Gauge(
    "rally_task_duration_seconds",
    "Duration of the Rally task in seconds",
    ["service", "scenario"],
    registry=registry,
)

rally_task_iterations_total = Gauge(
    "rally_task_iterations_total",
    "Total number of iterations in the Rally task",
    ["service", "scenario"],
    registry=registry,
)

rally_task_failures_total = Gauge(
    "rally_task_failures_total",
    "Number of failed iterations in the Rally task",
    ["service", "scenario"],
    registry=registry,
)

rally_task_sla_passed = Gauge(
    "rally_task_sla_passed",
    "Whether the SLA check passed (1) or failed (0)",
    ["service", "scenario"],
    registry=registry,
)

rally_service_status = Gauge(
    "rally_service_status",
    "Overall service status: 1=passed, 0=failed, -1=pending/skipped",
    ["service"],
    registry=registry,
)

rally_cleanup_failure = Gauge(
    "rally_cleanup_failure",
    "Whether scenario-created (s_rally_*) cleanup failed (1) or succeeded (0)",
    ["service"],
    registry=registry,
)

rally_orphaned_resources = Gauge(
    "rally_orphaned_resources",
    "Number of scenario-created (s_rally_*) orphaned resources",
    ["service", "resource_type"],
    registry=registry,
)

rally_context_cleanup_warning = Gauge(
    "rally_context_cleanup_warning",
    "Whether context-created (c_rally_*) resources were left behind (1) or not (0)",
    ["service"],
    registry=registry,
)

rally_context_orphaned_resources = Gauge(
    "rally_context_orphaned_resources",
    "Number of context-created (c_rally_*) orphaned resources",
    ["service", "resource_type"],
    registry=registry,
)

rally_rgw_orphaned_users = Gauge(
    "rally_rgw_orphaned_users",
    "Number of orphaned RGW implicit-tenant users detected during cleanup scans",
    registry=registry,
)

rally_rgw_orphaned_buckets = Gauge(
    "rally_rgw_orphaned_buckets",
    "Number of buckets owned by orphaned RGW implicit-tenant users",
    registry=registry,
)

rally_rgw_unknown_owner_orphans = Gauge(
    "rally_rgw_unknown_owner_orphans",
    "Number of orphaned RGW implicit-tenant users not present in the Rally provenance ledger",
    registry=registry,
)

rally_rgw_scan_ok = Gauge(
    "rally_rgw_scan_ok",
    "Whether RGW orphan scanning is healthy: 1=ok/skipped, 0=error",
    registry=registry,
)

rally_cleanup_scan_ok = Gauge(
    "rally_cleanup_scan_ok",
    (
        "Whether every OpenStack orphan listing in the last cleanup scan "
        "succeeded: 1=ok, 0=error (a failed listing reads as 0 orphans for "
        "its type, so the orphan gauges cannot be trusted while this is 0)"
    ),
    registry=registry,
)

rally_last_run_timestamp = Gauge(
    "rally_last_run_timestamp",
    "Epoch timestamp of the last Rally test run (its start time)",
    registry=registry,
)

rally_last_run_end_timestamp = Gauge(
    "rally_last_run_end_timestamp",
    (
        "Epoch timestamp at which the last Rally run finished: its start plus "
        "run_duration_seconds (just its start for a run aborted during setup, "
        "or before the duration is recorded). RallyStaleResults measures from "
        "here."
    ),
    registry=registry,
)

rally_overall_success = Gauge(
    "rally_overall_success",
    (
        "1 when at least one service passed and every other one passed or was "
        "skipped; 0 otherwise (any failed or pending, all skipped, or no data)"
    ),
    registry=registry,
)

rally_run_setup_ok = Gauge(
    "rally_run_setup_ok",
    (
        "Whether the last Rally run got past setup (1) or aborted before any "
        "test ran (0): its summary carries a top-level error "
        "(deployment_setup_failed, task_args_write_failed), so no per-service "
        "results exist. Only meaningful while rally_data_valid is 1; it keeps "
        "its last value while the summary is unreadable."
    ),
    registry=registry,
)

rally_schedule_interval_seconds = Gauge(
    "rally_schedule_interval_seconds",
    (
        "Longest expected gap between Rally runs, from RALLY_SCHEDULE_INTERVAL "
        "after the same whole-hour round-up cron applies"
    ),
    registry=registry,
)
rally_schedule_interval_seconds.set(SCHEDULE_INTERVAL_SECONDS)

rally_run_duration_seconds = Gauge(
    "rally_run_duration_seconds",
    (
        "Total duration of the last full Rally test suite run in seconds; 0 "
        "when the latest summary has none (a run aborted during setup, killed, "
        "or still finishing)"
    ),
    registry=registry,
)

rally_exporter_errors_total = Counter(
    "rally_exporter_errors_total",
    "Total number of errors reading or parsing result files",
    ["file"],
    registry=registry,
)

rally_data_valid = Gauge(
    "rally_data_valid",
    "Whether valid test result data is available (1) or not (0)",
    registry=registry,
)


# ---------------------------------------------------------------------------
# File Cache State
# Avoids redundant disk reads when data has not changed between scrapes.
# CACHE_MAX_AGE_SECONDS is a safety fallback: force re-read even if mtime
# appears unchanged (e.g., on filesystems with low-resolution timestamps).
# ---------------------------------------------------------------------------
CACHE_MAX_AGE_SECONDS: float = 60.0

# filename -> (mtime, data, time of the read)
_file_cache: dict[str, tuple[float, dict, float]] = {}

# Tracks the timestamp of the last summary we processed into labeled metrics.
# Only when this changes do we clear and rebuild per-service/scenario gauges.
_last_processed_ts: str = ""
_last_applied_cleanup: dict = {}


# ---------------------------------------------------------------------------
# Data Loading
# ---------------------------------------------------------------------------
def _load_cached_json(filename: str, default: dict) -> dict:
    """Load a JSON file with simple mtime-based caching.

    Returns default (and counts an error) when the file cannot be read.
    """
    cached_mtime, cached_data, cached_time = _file_cache.get(filename, (-1.0, {}, 0.0))
    path = os.path.join(RESULTS_DIR, filename)
    try:
        mtime = os.path.getmtime(path)
        now = time.time()
        if mtime == cached_mtime and (now - cached_time) < CACHE_MAX_AGE_SECONDS:
            return cached_data

        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (json.JSONDecodeError, OSError):
        rally_exporter_errors_total.labels(file=filename).inc()
        return default
    if data is None:  # a literal JSON null: keep the last real data cached
        _file_cache[filename] = (mtime, cached_data, now)
        return default
    _file_cache[filename] = (mtime, data, now)
    return data


def load_latest_summary() -> dict:
    """Load the latest summary JSON file, using mtime-based caching."""
    return _load_cached_json("latest_summary.json", {"timestamp": "none", "services": {}})


def load_cleanup_metrics() -> dict:
    """Load cleanup metrics JSON file, using mtime-based caching."""
    # init_state.sh seeds the file at boot, so missing/corrupt means the
    # pipeline is broken: never report a healthy scan then. Every other field
    # falls back to the .get() defaults in _apply_cleanup_metrics.
    return _load_cached_json("cleanup_metrics.json", {"openstack_scan_status": "error"})


def load_health() -> dict:
    """Load API health-check JSON file, using mtime-based caching.

    health.json is written by scripts/health_check.sh on its own ~15-minute
    cadence, independent of the Rally summary. init_state.sh seeds it at boot,
    so a missing/corrupt file is an error: the counter is incremented and the
    "unknown" default returned here sets rally_api_overall_up to 0.
    """
    return _load_cached_json("health.json", {"overall": "unknown", "services": {}})


def load_announcements() -> dict:
    """Load operator announcement state, using mtime-based caching.

    Unlike the always-seeded summary/cleanup/health files,
    announcement-state.json legitimately does not exist until the first
    `announce.sh post`. A missing file is therefore the normal pre-first-post
    state and must NOT increment rally_exporter_errors_total — it returns the
    empty default silently. Corrupt JSON (or other read errors) on an existing
    file still increments the counter via _load_cached_json.
    """
    filename = "announcement-state.json"
    if not os.path.exists(os.path.join(RESULTS_DIR, filename)):
        _file_cache.pop(filename, None)
        return {"announcements": []}
    return _load_cached_json(filename, {"announcements": []})


def parse_timestamp(ts: str) -> float:
    """Convert Rally timestamp string to epoch."""
    try:
        dt = datetime.strptime(ts, "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except (ValueError, TypeError):
        return 0.0


# ---------------------------------------------------------------------------
# Metrics Update
# ---------------------------------------------------------------------------
_SVC_MAP: dict = {
    "servers": "nova",
    "networks": "neutron",
    "routers": "neutron",
    "security_groups": "neutron",
    "volumes": "cinder",
    "images": "glance",
    "users": "keystone",
    "projects": "keystone",
}


def _apply_cleanup_metrics(cleanup: dict) -> None:
    """Apply cleanup orphan metrics from cleanup_metrics.json."""
    global _last_applied_cleanup
    if cleanup is _last_applied_cleanup:
        return
    _last_applied_cleanup = cleanup

    # cleanup_metrics.json is a full snapshot, so clear prior labels first to
    # avoid leaking stale orphan counts when the file is missing or malformed.
    for metric in [
        rally_cleanup_failure,
        rally_orphaned_resources,
        rally_context_cleanup_warning,
        rally_context_orphaned_resources,
    ]:
        metric.clear()

    for totals_key, details_key, flag_gauge, count_gauge in (
        # Scenario-created (s_rally_*) orphans — warning/critical severity
        ("orphaned_resources", "details",
         rally_cleanup_failure, rally_orphaned_resources),
        # Context-created (c_rally_*) orphans — info severity
        ("context_orphaned_resources", "context_details",
         rally_context_cleanup_warning, rally_context_orphaned_resources),
    ):
        for service, count in cleanup.get(totals_key, {}).items():
            flag_gauge.labels(service=service).set(1 if count > 0 else 0)
            count_gauge.labels(service=service, resource_type="total").set(count)

        for resource_type, count in cleanup.get(details_key, {}).items():
            svc = _SVC_MAP.get(resource_type, "unknown")
            count_gauge.labels(service=svc, resource_type=resource_type).set(count)

    rgw_scan_status = cleanup.get("rgw_scan_status", "skipped")
    rally_rgw_orphaned_users.set(cleanup.get("rgw_orphaned_users", 0))
    rally_rgw_orphaned_buckets.set(cleanup.get("rgw_orphaned_buckets", 0))
    rally_rgw_unknown_owner_orphans.set(cleanup.get("rgw_unknown_owner_orphans", 0))
    rally_rgw_scan_ok.set(0 if rgw_scan_status == "error" else 1)
    # Files written before openstack_scan_status existed lack the field: ok.
    rally_cleanup_scan_ok.set(
        0 if cleanup.get("openstack_scan_status", "ok") == "error" else 1
    )


def update_metrics():
    """Read latest results and update all Prometheus metrics.

    Summary-derived labeled metrics (per-service, per-scenario) are only cleared
    and rebuilt when the summary timestamp changes, to avoid transient metric gaps.

    rally_data_valid and rally_overall_success are always updated to reflect the
    current validity of the data. A summary carrying a top-level error (the
    run aborted before any test, e.g. deployment_setup_failed) is valid data
    about a failed run: it clears the per-service series, sets
    rally_overall_success, rally_run_setup_ok and rally_run_duration_seconds
    to 0, and advances rally_last_run_timestamp.
    """
    global _last_processed_ts

    summary = load_latest_summary()
    cleanup = load_cleanup_metrics()
    health = load_health()
    announcements = load_announcements()

    services = summary.get("services", {})
    current_ts = summary.get("timestamp", "")
    run_error = summary.get("error")
    is_valid = (bool(services) or bool(run_error)) and current_ts not in (
        "none",
        "waiting_for_first_run",
        "",
    )

    # Cleanup, health, and announcement metrics are always applied — each comes
    # from a separate file with its own independent update cycle (cleanup and
    # health refresh on the health-check/run cadences, announcements whenever an
    # operator runs announce.sh). Apply them before the validity check so these
    # signals stay current even when the Rally summary is missing or stale.
    _apply_cleanup_metrics(cleanup)
    apply_health_metrics(health)
    apply_announcement_metrics(announcements)

    if not is_valid:
        # No usable data: signal invalidity without disturbing labeled metrics.
        # Forget the processed timestamp so the next valid read rebuilds the
        # labeled series and overall success instead of keeping this 0.
        rally_data_valid.set(0)
        rally_overall_success.set(0)
        _last_processed_ts = ""
        return

    rally_data_valid.set(1)
    rally_run_setup_ok.set(0 if run_error else 1)

    # run_duration_seconds is written to the summary file after the test run
    # completes, potentially with the same timestamp as the initial write.
    # Update it (and the end timestamp derived from it) on every valid scrape
    # so corrections are never missed. A summary without one (an aborted run,
    # a run killed after build_summary, or one still finishing) counts as 0 for
    # BOTH gauges: its end time is then its start, and RallyStaleResults must
    # not add the previous run's duration to a threshold measured from it.
    run_duration = summary.get("run_duration_seconds", 0)
    if run_error or not isinstance(run_duration, (int, float)) or isinstance(run_duration, bool):
        run_duration = 0
    run_duration = max(run_duration, 0)
    rally_run_duration_seconds.set(run_duration)
    started = parse_timestamp(current_ts)
    if started > 0:
        rally_last_run_timestamp.set(started)
        rally_last_run_end_timestamp.set(started + run_duration)

    # If the summary timestamp hasn't changed, summary-derived labeled metrics
    # are already up-to-date. Skip the clear+rebuild to avoid transient gaps.
    if current_ts == _last_processed_ts:
        return

    _last_processed_ts = current_ts

    # New data: clear only summary-derived labeled metrics, then rebuild.
    for metric in [
        rally_task_success,
        rally_task_duration_seconds,
        rally_task_iterations_total,
        rally_task_failures_total,
        rally_task_sla_passed,
        rally_service_status,
    ]:
        metric.clear()

    # Per-service metrics. A run-level error means nothing was tested, so the
    # run failed even though there are no per-service results to say so.
    # "skipped" is neutral (leaves all_passed untouched), but at least one
    # service must pass so an all-skipped run is not green. Pending and
    # unknown statuses clear all_passed (KEEP IN SYNC with os_helpers.sh and
    # dashboard/js/status.js via testdata/run_status_cases.json).
    all_passed = not run_error
    any_passed = False
    for service, data in services.items():
        status = data.get("status", "pending")

        if status == "passed":
            rally_service_status.labels(service=service).set(1)
            any_passed = True
        elif status == "failed":
            rally_service_status.labels(service=service).set(0)
            all_passed = False
        else:
            rally_service_status.labels(service=service).set(-1)
            if status != "skipped":
                all_passed = False

        for scenario in data.get("scenarios", []):
            name = scenario.get("name", "unknown")
            failures = scenario.get("failures", 0)
            if failures != 0:
                all_passed = False
            for gauge, value in (
                (rally_task_duration_seconds, scenario.get("duration", 0)),
                (rally_task_iterations_total, scenario.get("iterations", 0)),
                (rally_task_failures_total, failures),
                (rally_task_success, 1 if failures == 0 else 0),
                (rally_task_sla_passed, 1 if scenario.get("sla", False) else 0),
            ):
                gauge.labels(service=service, scenario=name).set(value)

    rally_overall_success.set(1 if (all_passed and any_passed) else 0)


# ---------------------------------------------------------------------------
# Flask Routes
# ---------------------------------------------------------------------------
@app.route("/metrics")
def metrics():
    """Prometheus metrics endpoint."""
    update_metrics()
    return Response(
        generate_latest(registry),
        mimetype=CONTENT_TYPE_LATEST,
    )


@app.route("/health")
def health():
    """Health check endpoint."""
    return jsonify({"status": "ok", "timestamp": time.time()})


@app.route("/ready")
def ready():
    """Readiness check endpoint."""
    summary = load_latest_summary()
    reasons = []

    timestamp = summary.get("timestamp", "")
    if timestamp in ("waiting_for_first_run", "none", ""):
        reasons.append("timestamp_missing")
        age_minutes = None
    else:
        try:
            parsed = datetime.strptime(timestamp, "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
            age = datetime.now(timezone.utc) - parsed
            age_minutes = age.total_seconds() / 60.0
            if age >= timedelta(minutes=READY_MAX_AGE_MINUTES):
                reasons.append("timestamp_too_old")
        except (ValueError, TypeError):
            age_minutes = None
            reasons.append("timestamp_invalid")

    services = summary.get("services", {})
    if not any(
        data.get("status", "pending") != "pending"
        for data in services.values()
        if isinstance(data, dict)
    ):
        reasons.append("all_services_pending")

    if reasons:
        return jsonify({"ready": False, "reasons": reasons}), 503

    return jsonify(
        {
            "ready": True,
            "timestamp": timestamp,
            "age_minutes": round(age_minutes, 2),
        }
    ), 200


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
if __name__ == "__main__":
    print(f"Rally Exporter starting on port {EXPORTER_PORT}...")
    app.run(host="0.0.0.0", port=EXPORTER_PORT, debug=False)
