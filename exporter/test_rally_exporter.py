"""Unit tests for rally_exporter.py."""
import json
import os
import time
from pathlib import Path

import pytest

import metrics_common as mc
import rally_exporter as exporter
from exporter_testlib import make_cleanup, make_summary, metrics_output, scrape

RUN_STATUS_CASES = json.loads(
    (Path(__file__).resolve().parents[1] / "testdata" / "run_status_cases.json").read_text()
)["cases"]


class TestParseTimestamp:
    def test_known_epoch(self):
        # 2024-01-01T12:00:00Z = 1704110400
        assert exporter.parse_timestamp("20240101T120000Z") == pytest.approx(1704110400.0)

    @pytest.mark.parametrize(
        "invalid_value",
        ["", "not-a-date", None],
    )
    def test_invalid_values_return_zero(self, invalid_value):
        assert exporter.parse_timestamp(invalid_value) == 0.0


class TestLoadLatestSummary:
    def test_caches_on_same_mtime(self, results_dir):
        """File is not re-read when mtime is unchanged and cache is fresh."""
        summary = make_summary()
        path = results_dir / "latest_summary.json"
        path.write_text(json.dumps(summary))
        # First call loads and caches
        exporter.load_latest_summary()
        # Overwrite file content but preserve mtime to simulate no-change
        saved_mtime = path.stat().st_mtime
        path.write_text(json.dumps(make_summary(timestamp="20991231T235959Z")))
        os.utime(path, (saved_mtime, saved_mtime))
        result = exporter.load_latest_summary()
        assert result["timestamp"] == "20240101T120000Z"  # original cached value

    def test_reloads_when_mtime_changes(self, results_dir):
        """File is re-read when mtime changes."""
        path = results_dir / "latest_summary.json"
        path.write_text(json.dumps(make_summary(timestamp="20240101T120000Z")))
        exporter.load_latest_summary()
        # Write new content and let mtime advance naturally
        time.sleep(0.01)
        path.write_text(json.dumps(make_summary(timestamp="20240202T120000Z")))
        result = exporter.load_latest_summary()
        assert result["timestamp"] == "20240202T120000Z"


TASK_GAUGES = (
    "rally_task_success",
    "rally_task_duration_seconds",
    "rally_task_iterations_total",
    "rally_task_failures_total",
    "rally_task_sla_passed",
)


class TestUpdateMetrics:
    @pytest.mark.parametrize(
        "summary",
        [
            pytest.param(None, id="missing_file"),
            pytest.param("not valid json {{", id="corrupt_file"),
            pytest.param({"timestamp": "20240101T120000Z", "services": {}}, id="empty_services"),
            pytest.param(
                {
                    "timestamp": "waiting_for_first_run",
                    "services": {
                        "nova": {
                            "status": "pending",
                            "duration": 0,
                            "total_iterations": 0,
                            "failed_iterations": 0,
                            "sla_passed": True,
                            "scenarios": [],
                        }
                    },
                },
                id="waiting_for_first_run",
            ),
        ],
    )
    def test_invalid_summary_sets_data_invalid(self, results_dir, summary):
        """Missing, corrupt, empty-services, or seed/waiting summaries must not report success."""
        if summary is not None:
            (results_dir / "latest_summary.json").write_text(
                summary if isinstance(summary, str) else json.dumps(summary))
        exporter.rally_data_valid.set(1)
        exporter.rally_overall_success.set(1)
        exporter.update_metrics()
        output = metrics_output()
        assert "rally_data_valid 0.0" in output
        assert "rally_overall_success 0.0" in output

    def test_valid_passing_data_reports_success(self, results_dir):
        """Valid summary with all services passing → success=1, data_valid=1."""
        (results_dir / "latest_summary.json").write_text(json.dumps(make_summary()))
        exporter.update_metrics()
        output = metrics_output()
        assert "rally_data_valid 1.0" in output
        assert "rally_overall_success 1.0" in output

    @pytest.mark.parametrize(
        "case",
        RUN_STATUS_CASES,
        ids=[c["id"] for c in RUN_STATUS_CASES],
    )
    def test_run_status_cases_overall_success(self, results_dir, case):
        (results_dir / "latest_summary.json").write_text(json.dumps(case["summary"]))
        exporter.update_metrics()
        expected = 1.0 if case["passed"] else 0.0
        assert exporter.registry.get_sample_value("rally_overall_success") == expected

    def test_per_scenario_task_gauges(self, results_dir):
        """Each scenario's rally_task_* series carries its own values; a
        scenario with failures reads rally_task_success 0 even when its
        service's other scenarios pass."""
        summary = make_summary(services={
            "nova": {
                "status": "failed", "duration": 13.5, "total_iterations": 6,
                "failed_iterations": 1, "sla_passed": False,
                "scenarios": [
                    {"name": "Boot", "duration": 10.0, "iterations": 2, "failures": 0, "sla": True},
                    {"name": "Resize", "duration": 3.5, "iterations": 4, "failures": 1, "sla": False},
                ],
            },
        })
        (results_dir / "latest_summary.json").write_text(json.dumps(summary))
        exporter.update_metrics()

        def sample(metric, scenario):
            return exporter.registry.get_sample_value(
                metric, {"service": "nova", "scenario": scenario})

        assert [sample(m, "Boot") for m in TASK_GAUGES] == [1, 10.0, 2, 0, 1]
        assert [sample(m, "Resize") for m in TASK_GAUGES] == [0, 3.5, 4, 1, 0]

    def test_labeled_metrics_retained_on_same_timestamp(self, results_dir):
        """Labeled metrics are not cleared when timestamp is unchanged."""
        path = results_dir / "latest_summary.json"
        path.write_text(json.dumps(make_summary()))
        exporter.update_metrics()
        # Confirm service metric is set
        output1 = metrics_output()
        assert 'rally_service_status{service="nova"} 1.0' in output1
        # Second scrape with same timestamp — metrics should stay
        exporter.update_metrics()
        output2 = metrics_output()
        assert 'rally_service_status{service="nova"} 1.0' in output2

    def test_labeled_metrics_rebuilt_on_new_timestamp(self, results_dir):
        """Labeled metrics are rebuilt when timestamp changes."""
        scrape(results_dir, summary=make_summary(timestamp="20240101T120000Z"))
        assert 'rally_service_status{service="nova"} 1.0' in metrics_output()
        # New run with nova failing
        scrape(results_dir, summary=make_summary(
            timestamp="20240101T160000Z",
            services={
                "nova": {
                    "status": "failed",
                    "duration": 5.0,
                    "total_iterations": 2,
                    "failed_iterations": 1,
                    "sla_passed": False,
                    "scenarios": [
                        {"name": "CreateDeleteServer", "duration": 5.0, "iterations": 2, "failures": 1, "sla": False}
                    ],
                }
            }
        ))
        output = metrics_output()
        assert 'rally_service_status{service="nova"} 0.0' in output

    def test_cleanup_metrics_update_on_same_summary_timestamp(self, results_dir):
        """Cleanup metrics update even when summary timestamp is unchanged."""
        scrape(results_dir, summary=make_summary(), cleanup=make_cleanup(s_nova=0))
        assert 'rally_cleanup_failure{service="nova"} 0.0' in metrics_output()

        # Write new cleanup data but keep the same summary file
        scrape(results_dir, cleanup=make_cleanup(s_nova=3))
        # Cleanup metric must reflect new value even though summary timestamp unchanged
        assert 'rally_cleanup_failure{service="nova"} 1.0' in metrics_output()
        assert 'rally_context_cleanup_warning{service="nova"} 0.0' in metrics_output()

    def test_cleanup_metrics_update_when_summary_invalid(self, results_dir):
        """Cleanup metrics update even when summary file is missing/invalid."""
        cleanup_path = results_dir / "cleanup_metrics.json"
        cleanup_path.write_text(json.dumps(make_cleanup(s_nova=2)))
        # No summary file — update_metrics would otherwise return early
        exporter.update_metrics()
        output = metrics_output()
        assert "rally_data_valid 0.0" in output
        assert 'rally_cleanup_failure{service="nova"} 1.0' in output

    def test_cleanup_labels_clear_when_cleanup_file_disappears(self, results_dir):
        """Cleanup labels should not linger after the cleanup snapshot disappears."""
        summary_path = results_dir / "latest_summary.json"
        cleanup_path = results_dir / "cleanup_metrics.json"

        summary_path.write_text(json.dumps(make_summary()))
        cleanup_path.write_text(json.dumps(make_cleanup(s_nova=2, c_nova=1)))
        exporter.update_metrics()

        sample = exporter.registry.get_sample_value
        servers = {"service": "nova", "resource_type": "servers"}
        total = {"service": "nova", "resource_type": "total"}
        output = metrics_output()
        assert 'rally_cleanup_failure{service="nova"} 1.0' in output
        assert 'rally_context_cleanup_warning{service="nova"} 1.0' in output
        assert sample("rally_orphaned_resources", servers) == 2
        assert sample("rally_context_orphaned_resources", servers) == 1
        assert sample("rally_orphaned_resources", total) == 2
        assert sample("rally_context_orphaned_resources", total) == 1

        cleanup_path.unlink()
        exporter.update_metrics()

        output = metrics_output()
        assert 'rally_cleanup_failure{service="nova"}' not in output
        assert sample("rally_orphaned_resources", servers) is None
        assert 'rally_context_cleanup_warning{service="nova"}' not in output
        assert sample("rally_context_orphaned_resources", servers) is None

    def test_rgw_metrics_follow_cleanup_file(self, results_dir):
        scrape(results_dir, summary=make_summary(),
               cleanup=make_cleanup(rgw_status="ok", rgw_users=2, rgw_buckets=5, rgw_unknown=1))

        output = metrics_output()
        assert "rally_rgw_orphaned_users 2.0" in output
        assert "rally_rgw_orphaned_buckets 5.0" in output
        assert "rally_rgw_unknown_owner_orphans 1.0" in output
        assert "rally_rgw_scan_ok 1.0" in output

    def test_rgw_scan_error_sets_scan_ok_zero(self, results_dir):
        scrape(results_dir, summary=make_summary(),
               cleanup=make_cleanup(rgw_status="error", rgw_users=1, rgw_buckets=2))

        output = metrics_output()
        assert "rally_rgw_scan_ok 0.0" in output

    def test_missing_or_corrupt_cleanup_file_is_not_a_healthy_scan(self, results_dir):
        (results_dir / "latest_summary.json").write_text(json.dumps(make_summary()))
        exporter.update_metrics()  # no cleanup_metrics.json at all
        assert "rally_cleanup_scan_ok 0.0" in metrics_output()
        assert "rally_rgw_scan_ok 1.0" in metrics_output()  # no false RGW alert

        cleanup_path = results_dir / "cleanup_metrics.json"
        cleanup_path.write_text(json.dumps(make_cleanup()))
        exporter.update_metrics()
        assert "rally_cleanup_scan_ok 1.0" in metrics_output()

        cleanup_path.write_text("{not json")
        os.utime(cleanup_path, (time.time() + 5, time.time() + 5))
        exporter.update_metrics()
        assert "rally_cleanup_scan_ok 0.0" in metrics_output()

    def test_openstack_scan_error_sets_cleanup_scan_ok_zero(self, results_dir):
        scrape(results_dir, summary=make_summary(), cleanup=make_cleanup(openstack_status="error"))
        assert "rally_cleanup_scan_ok 0.0" in metrics_output()

        # Recovery flips it back; a pre-field file (no key) also reads as ok.
        legacy = make_cleanup()
        del legacy["openstack_scan_status"]
        scrape(results_dir, cleanup=legacy)
        assert "rally_cleanup_scan_ok 1.0" in metrics_output()


class TestCronSpacing:
    """KEEP IN SYNC with entrypoint_config.sh::make_cron_schedule."""

    @pytest.mark.parametrize(
        "raw, expected_minutes",
        [
            ("15", 15),
            ("45", 45),
            ("015", 15),
            ("60", 60),
            ("61", 120),
            ("90", 120),
            ("240", 240),
            ("1439", 1440),
            ("1440", 1440),
            (None, 240),
            ("", 240),
            ("4h", 240),
            ("0", 240),
            ("1441", 240),
        ],
    )
    def test_spacing(self, raw, expected_minutes):
        assert mc.cron_spacing_seconds(raw, 240) == expected_minutes * 60
