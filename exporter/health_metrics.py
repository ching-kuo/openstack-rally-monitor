"""API health-check gauges, read from health.json (written by health_check.sh)."""

import os
import time

from prometheus_client import Gauge

from metrics_common import HEALTH_INTERVAL_SECONDS, parse_iso8601, registry

def parse_check_timeout(raw: str | None, default: int = 300) -> int:
    """Parse HEALTH_CHECK_TIMEOUT (seconds, 1..3600).

    entrypoint.sh normalizes and exports it for both this exporter and
    health_check.sh (which kills the checker after it), so both read the same
    value. KEEP IN SYNC: the 300 default and 1..3600 bounds with entrypoint.sh /
    entrypoint_config.sh::normalize_timeout and health_check.sh's fallback.
    """
    try:
        seconds = int(raw) if raw else default
    except ValueError:
        return default
    return seconds if 1 <= seconds <= 3600 else default


HEALTH_CHECK_TIMEOUT_SECONDS = parse_check_timeout(os.environ.get("HEALTH_CHECK_TIMEOUT"))


def stale_after_seconds(interval_seconds: int) -> int:
    """Age after which health.json counts as stale for a check interval.

    A health.json older than this means the health pipeline has stopped (cron
    died, a check hung, the volume went read-only), so its last values must not
    be reported as current. Three intervals normally; the floor covers short
    intervals, where one slow check (killed at the timeout) would otherwise
    read as stale. The timestamp is written when a check finishes, so the next
    one lands at most an interval plus the timeout later; the extra minute
    absorbs cron jitter. KEEP IN SYNC with scripts/init_state.sh, which
    writes the same value as dashboard_config.json's health_stale_after_seconds.
    """
    return max(3 * interval_seconds, interval_seconds + HEALTH_CHECK_TIMEOUT_SECONDS + 60)


HEALTH_STALE_AFTER_SECONDS = stale_after_seconds(HEALTH_INTERVAL_SECONDS)

rally_api_up = Gauge(
    "rally_api_up",
    (
        "Whether the API health check for a service reported reachable (1) or "
        'down (0). "degraded" (the service answered but exceeded '
        "HEALTH_LATENCY_WARN_MS) counts as up (1)."
    ),
    ["service"],
    registry=registry,
)

rally_api_latency_milliseconds = Gauge(
    "rally_api_latency_milliseconds",
    (
        "Latency in milliseconds of the last API health check for a service; "
        "a slow (degraded) service shows only here."
    ),
    ["service"],
    registry=registry,
)

rally_api_overall_up = Gauge(
    "rally_api_overall_up",
    (
        'Overall API reachability: 1 = the last check was "up" or "degraded"; '
        "0 = down, or no valid signal (unknown, missing, corrupt or stale "
        "health.json)."
    ),
    registry=registry,
)

rally_api_last_check_timestamp = Gauge(
    "rally_api_last_check_timestamp",
    (
        "Epoch timestamp of the last health check this exporter read; "
        "kept while health.json is missing or corrupt, 0 until a check with a "
        "parseable timestamp has been seen"
    ),
    registry=registry,
)

rally_api_stale_after_seconds = Gauge(
    "rally_api_stale_after_seconds",
    (
        "Age in seconds after which health.json counts as stale: three "
        "health-check intervals (as cron spaces HEALTH_CHECK_INTERVAL), but "
        "never less than one interval plus the checker timeout. A stale file "
        "drops the per-service rally_api_* series and sets "
        "rally_api_overall_up to 0."
    ),
    registry=registry,
)

rally_api_stale_after_seconds.set(HEALTH_STALE_AFTER_SECONDS)


def apply_health_metrics(health: dict) -> None:
    """Apply API health-check metrics from health.json.

    Called on every scrape regardless of whether the Rally summary changed,
    because health.json updates on its own ~15-minute cycle (written by
    health_check.sh). Clears before setting, so a service that drops out of a
    later health.json does not leave a stale labeled series behind.

    Staleness is re-evaluated on every scrape, because an unchanged file ages:
    when health.json is older than HEALTH_STALE_AFTER_SECONDS (or has no
    parseable timestamp) the pipeline has stopped, so its last values are not
    reported as current — per-service series are dropped and the overall gauge
    fails closed to 0, exactly as for a corrupt file.
    """
    checked_at = parse_iso8601(health.get("timestamp")) or 0.0
    # A missing or corrupt health.json has no timestamp of its own; the gauge
    # keeps the last parseable one so RallyApiHealthStale (which ignores 0 =
    # never checked, the fresh-boot case) still fires once it ages. After an
    # exporter restart onto a broken file it is 0 again and RallyApiSignalLost
    # is the remaining signal.
    if checked_at > 0:
        rally_api_last_check_timestamp.set(checked_at)
    stale = checked_at <= 0 or (time.time() - checked_at) > HEALTH_STALE_AFTER_SECONDS

    rally_api_up.clear()
    rally_api_latency_milliseconds.clear()

    services = {} if stale else health.get("services", {})
    if isinstance(services, dict):
        for service, info in services.items():
            if not isinstance(info, dict):
                continue
            status = info.get("status")
            rally_api_up.labels(service=service).set(0 if status == "down" else 1)
            latency = info.get("latency_ms")
            if isinstance(latency, (int, float)) and not isinstance(latency, bool):
                rally_api_latency_milliseconds.labels(service=service).set(latency)

    reachable = not stale and health.get("overall") in ("up", "degraded")
    rally_api_overall_up.set(1 if reachable else 0)
