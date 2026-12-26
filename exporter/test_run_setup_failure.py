"""Exporter gauges for a run that aborts before any test (rally_exporter.py)."""
import json

import pytest

import rally_exporter as exporter
from exporter_testlib import make_summary, metrics_output, scrape

FAILURE_SUMMARY = {
    "timestamp": "20240101T160000Z",
    "error": "deployment_setup_failed",
    "error_detail": "401 Unauthorized",
    "services": {},
}


class TestRunSetupFailure:
    """A run that aborts before any test ({services: {}, error}) is a real,
    failed run -- not "no data"."""

    def test_failure_summary_is_valid_but_failed(self, results_dir):
        scrape(results_dir, summary=make_summary(timestamp="20240101T120000Z"))
        assert 'rally_service_status{service="nova"} 1.0' in metrics_output()

        scrape(results_dir, summary=FAILURE_SUMMARY)
        output = metrics_output()
        assert "rally_data_valid 1.0" in output
        assert "rally_overall_success 0.0" in output
        assert "rally_run_setup_ok 0.0" in output
        # The last green per-service series must not survive the failed run.
        assert "rally_service_status{" not in output
        assert "rally_task_success{" not in output
        # The failed run is the newest run: staleness alerts must not fire.
        assert "rally_last_run_timestamp 1.7041248e+09" in output

    @pytest.mark.parametrize(
        "summary",
        [
            pytest.param(FAILURE_SUMMARY, id="aborted-in-setup"),
            # Killed after build_summary: services, but no run_duration_seconds.
            pytest.param({"timestamp": "20240101T160000Z", "services": make_summary()["services"]},
                         id="killed-before-duration"),
        ],
    )
    def test_run_without_duration_resets_duration_and_end_time(self, results_dir, summary):
        """The previous run's duration must not linger: the end time of a run
        without one is its start, and RallyStaleResults adds the duration to a
        threshold measured from there."""
        sample = exporter.registry.get_sample_value
        scrape(results_dir, summary=make_summary(timestamp="20240101T120000Z", run_duration=600))
        assert sample("rally_run_duration_seconds") == 600
        assert sample("rally_last_run_end_timestamp") == 1704110400 + 600

        scrape(results_dir, summary=summary)
        assert sample("rally_run_duration_seconds") == 0
        assert sample("rally_last_run_end_timestamp") == 1704124800

    def test_normal_summary_sets_run_setup_ok(self, results_dir):
        (results_dir / "latest_summary.json").write_text(json.dumps(make_summary()))
        exporter.update_metrics()
        assert "rally_run_setup_ok 1.0" in metrics_output()

    def test_service_failed_to_start_fails_overall(self, results_dir):
        """A service whose Rally task never started is reported failed by
        build_summary (with an error field) and must clear overall success."""
        summary = make_summary(services={
            "nova": {
                "status": "failed",
                "error": "task_failed_to_start",
                "duration": 0,
                "total_iterations": 0,
                "failed_iterations": 0,
                "sla_passed": True,
                "scenarios": [],
            }
        })
        (results_dir / "latest_summary.json").write_text(json.dumps(summary))
        exporter.update_metrics()
        output = metrics_output()
        assert 'rally_service_status{service="nova"} 0.0' in output
        assert "rally_overall_success 0.0" in output
        assert "rally_data_valid 1.0" in output

    def test_recovers_after_transient_invalid_read(self, results_dir):
        """A transiently unreadable summary followed by the same valid summary
        must restore overall success and the labeled series, although that
        timestamp was already processed."""
        path = results_dir / "latest_summary.json"
        path.write_text(json.dumps(make_summary()))
        exporter.update_metrics()
        path.unlink()
        exporter.update_metrics()
        assert "rally_overall_success 0.0" in metrics_output()

        scrape(results_dir, summary=make_summary())
        output = metrics_output()
        assert "rally_overall_success 1.0" in output
        assert 'rally_service_status{service="nova"} 1.0' in output
