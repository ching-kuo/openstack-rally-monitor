"""The exporter's Flask endpoints: /health, /ready and /metrics."""
import json
import time

import pytest

from exporter_testlib import make_summary


class TestHealthEndpoint:
    def test_returns_200_with_ok(self, client, results_dir):
        resp = client.get("/health")
        assert resp.status_code == 200
        data = resp.get_json()
        assert data["status"] == "ok"
        assert "timestamp" in data


class TestReadyEndpoint:
    def test_not_ready_when_no_results(self, client, results_dir):
        resp = client.get("/ready")
        assert resp.status_code == 503
        assert resp.get_json() == {
            "ready": False, "reasons": ["timestamp_missing", "all_services_pending"]}

    def test_not_ready_when_all_pending(self, client, results_dir):
        ts = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
        summary = make_summary(timestamp=ts, services={"nova": {"status": "pending"}})
        (results_dir / "latest_summary.json").write_text(json.dumps(summary))
        resp = client.get("/ready")
        assert resp.status_code == 503
        assert resp.get_json() == {"ready": False, "reasons": ["all_services_pending"]}

    @pytest.mark.parametrize(
        ("timestamp", "reason"),
        [
            pytest.param("20200101T000000Z", "timestamp_too_old", id="too-old"),
            pytest.param("2024-01-01T00:00:00Z", "timestamp_invalid", id="iso-not-compact"),
        ],
    )
    def test_not_ready_when_timestamp_unusable(self, client, results_dir, timestamp, reason):
        (results_dir / "latest_summary.json").write_text(json.dumps(make_summary(timestamp=timestamp)))
        resp = client.get("/ready")
        assert resp.status_code == 503
        assert resp.get_json() == {"ready": False, "reasons": [reason]}

    def test_ready_with_recent_valid_results(self, client, results_dir):
        ts = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
        summary = make_summary(timestamp=ts)
        (results_dir / "latest_summary.json").write_text(json.dumps(summary))
        resp = client.get("/ready")
        assert resp.status_code == 200
        data = resp.get_json()
        assert data["ready"] is True


class TestMetricsEndpoint:
    def test_serves_prometheus_text_with_expected_metrics(self, client, results_dir):
        (results_dir / "latest_summary.json").write_text(json.dumps(make_summary()))
        resp = client.get("/metrics")
        assert resp.status_code == 200
        assert "text/plain" in resp.content_type
        assert b"rally_data_valid 1.0" in resp.data  # the scrape refreshed the data
