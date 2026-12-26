"""Fixtures shared by the exporter test modules."""
import os

import pytest

# The exporter reads these at import; the tests assert the documented defaults.
for _var in ("RALLY_SCHEDULE_INTERVAL", "HEALTH_CHECK_INTERVAL", "HEALTH_CHECK_TIMEOUT"):
    os.environ.pop(_var, None)

import announcement_metrics as am
import health_metrics as hm
import rally_exporter as exporter


@pytest.fixture(autouse=True)
def reset_module_state():
    """Reset module-level cache and metric state between tests."""
    exporter._file_cache.clear()
    exporter._last_processed_ts = ""
    exporter._last_applied_cleanup = {}
    # Reset scalar metrics
    exporter.rally_data_valid.set(0)
    exporter.rally_overall_success.set(0)
    exporter.rally_last_run_timestamp.set(0)
    exporter.rally_last_run_end_timestamp.set(0)
    exporter.rally_run_duration_seconds.set(0)
    am.rally_maintenance_mode.set(0)
    exporter.rally_run_setup_ok.set(0)
    hm.rally_api_last_check_timestamp.set(0)
    # Clear labeled metrics
    for m in [
        exporter.rally_task_success,
        exporter.rally_task_duration_seconds,
        exporter.rally_task_iterations_total,
        exporter.rally_task_failures_total,
        exporter.rally_task_sla_passed,
        exporter.rally_service_status,
        exporter.rally_cleanup_failure,
        exporter.rally_orphaned_resources,
        exporter.rally_context_cleanup_warning,
        exporter.rally_context_orphaned_resources,
        hm.rally_api_up,
        hm.rally_api_latency_milliseconds,
        am.rally_announcement_active,
    ]:
        m.clear()
    exporter.rally_rgw_orphaned_users.set(0)
    exporter.rally_rgw_orphaned_buckets.set(0)
    exporter.rally_rgw_unknown_owner_orphans.set(0)
    exporter.rally_rgw_scan_ok.set(1)
    exporter.rally_cleanup_scan_ok.set(1)
    # rally_api_overall_up is unlabeled, so .clear() is unsupported.
    hm.rally_api_overall_up.set(0)


@pytest.fixture
def results_dir(tmp_path, monkeypatch):
    """Temporary results directory with RESULTS_DIR patched."""
    monkeypatch.setattr(exporter, "RESULTS_DIR", str(tmp_path))
    return tmp_path


@pytest.fixture
def client():
    """Flask test client."""
    exporter.app.config["TESTING"] = True
    with exporter.app.test_client() as c:
        yield c
