#!/usr/bin/env python3
"""Single-session OpenStack API health checker.

This module authenticates ONCE (one openstacksdk Connection, one token), times
that initial token issuance as the keystone check, then issues one cheap
read-only GET per dependent service reusing the cached token. The result is the
``health.json`` document, emitted on stdout; ``health_check.sh`` owns writing
the files and history.

A third status -- ``degraded`` -- is reported when a call succeeds but takes
longer than ``HEALTH_LATENCY_WARN_MS`` (default 5000). ``degraded`` counts as
UP for availability/uptime purposes (the service is reachable, just slow); the
distinction surfaces as an amber cell on the dashboard and in the latency gauge.
"""
from __future__ import annotations

import json
import os
import re
import sys
import time
from collections.abc import Callable
from datetime import datetime, timezone

# Service check order. keystone is first and special (its "check" is the token
# issuance done while opening the connection); the remaining five are timed
# read-only GETs that reuse the cached token. This tuple is the set of services
# for which we have a *registered checker*; RALLY_SERVICES selects a subset of
# {keystone} | DEPENDENT_SERVICES (configured names without a checker are
# skipped -- see run_checks).
DEPENDENT_SERVICES = ("nova", "neutron", "glance", "cinder", "swift")

DEFAULT_WARN_MS = 5000

# Per-request timeout (seconds) for every API call, token issuance included.
# Without it one hung endpoint blocks the checker until health_check.sh's
# `timeout` backstop kills it and reports every service down.
API_TIMEOUT_SECONDS = 30

# Default monitored service set; mirrors os_helpers.sh DEFAULT_RALLY_SERVICES.
DEFAULT_RALLY_SERVICES = ("keystone", "nova", "neutron", "glance", "cinder", "swift")


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


_SERVICE_NAME_RE = re.compile(r"[a-z0-9_-]+")  # fullmatch: `$` allows a trailing \n


def parse_rally_services(raw: str | None) -> tuple:
    """Parse RALLY_SERVICES into a normalized, ordered tuple of service names.

    The rules, and the reason for the allowlist, are documented at
    os_helpers.sh's parse_rally_services; keep it, this and
    health_fallback_filter.jq in sync. Dropped tokens are warned to stderr. An
    unset/empty value (or one that normalizes to nothing, including when every
    token is dropped by the allowlist) falls back to ``DEFAULT_RALLY_SERVICES``.

    keystone is ALWAYS included in the effective set and placed first: the
    health check must authenticate regardless (the openstacksdk session), and
    that token issuance *is* a keystone availability check. Listing it
    explicitly anywhere is harmless (deduped). This keeps health.json honest --
    auth liveness is always reported -- and means "keystone" never silently
    disappears from the dashboard/exporter even if an operator trims it out.
    """
    names = []
    seen = set()
    for token in (raw or "").split(","):
        name = "".join(token.split()).lower()
        if not name or name in seen:
            continue
        if not _SERVICE_NAME_RE.fullmatch(name):
            print(
                f"api_health_check: dropping invalid service name "
                f"'{name}' (allowlist ^[a-z0-9_-]+$)",
                file=sys.stderr,
            )
            continue
        seen.add(name)
        names.append(name)

    return ("keystone", *(n for n in names or DEFAULT_RALLY_SERVICES if n != "keystone"))


def parse_warn_ms(raw: str | None) -> int:
    """Parse HEALTH_LATENCY_WARN_MS defensively.

    Unset, garbage, empty, negative, or non-integer values fall back to
    ``DEFAULT_WARN_MS`` so a typo in the environment can never silently disable
    the degraded threshold or make every check degraded.
    """
    try:
        value = int(raw)
    except (TypeError, ValueError):  # TypeError: None (unset)
        return DEFAULT_WARN_MS
    if value <= 0:
        return DEFAULT_WARN_MS
    return value


def _consume_one(generator) -> None:
    """Consume at most one item from a generator/iterable.

    The SDK list calls (``servers``/``networks``/``images``/``volumes``) return
    lazy generators; merely calling them does not hit the API. ``next()`` forces
    exactly one page/item to be fetched -- the cheapest way to prove the service
    answered -- and a ``StopIteration`` (empty result) is success, not failure.
    """
    next(iter(generator), None)


def _service_probes(conn):
    """Map each dependent service to a zero-arg callable that performs its GET.

    Bound here (not at import) so the connection-like object can be a test fake.
    Calls are the cheapest read-only operations the SDK offers.
    """
    return {
        "nova": lambda: _consume_one(conn.compute.servers(limit=1)),
        "neutron": lambda: _consume_one(conn.network.networks(limit=1)),
        "glance": lambda: _consume_one(conn.image.images(limit=1)),
        "cinder": lambda: _consume_one(conn.block_storage.volumes(limit=1)),
        # get_account_metadata is a single HEAD on the account, cheaper than
        # listing containers and sufficient to prove Swift answered.
        "swift": lambda: conn.object_store.get_account_metadata(),
    }


def _classify(latency_ms: int, warn_ms: int) -> str:
    """Map a successful call's latency to 'up' or 'degraded'."""
    return "degraded" if latency_ms > warn_ms else "up"


def _result(status: str, latency_ms: int, checked_at: str) -> dict:
    return {"status": status, "latency_ms": latency_ms, "checked_at": checked_at}


def _probe(call: Callable[[], object], now_fn: Callable[[], str], warn_ms: int) -> dict:
    """Time ``call()`` and return its result; any exception means "down"."""
    checked_at = now_fn()
    t0 = time.monotonic()
    try:
        call()
        reachable = True
    except Exception:  # noqa: BLE001 - any SDK/auth error means the service is down
        reachable = False
    ms = round((time.monotonic() - t0) * 1000)
    return _result(_classify(ms, warn_ms) if reachable else "down", ms, checked_at)


def _overall(services: dict) -> str:
    """Aggregate per-service statuses with precedence down > degraded > up."""
    statuses = [svc["status"] for svc in services.values()]
    if "down" in statuses:
        return "down"
    if "degraded" in statuses:
        return "degraded"
    return "up"


def run_checks(conn, now_fn=None, warn_ms: int = DEFAULT_WARN_MS, services=None) -> dict:
    """Run health checks against ``conn`` and return the health document.

    ``conn`` may be a real openstacksdk Connection or any object exposing the
    same ``authorize()`` method and ``compute``/``network``/``image``/
    ``block_storage``/``object_store`` proxies (tests inject a fake).

    ``now_fn`` (defaults to ``_utc_now_iso``) stamps every result's
    ``checked_at`` and the document ``timestamp`` -- injected so tests get
    deterministic timestamps. ``warn_ms`` is the degraded threshold.

    ``services`` is the effective monitored set (normalized, keystone first);
    defaults to the full known set. A configured service with NO registered
    checker (e.g. "octavia") is SKIPPED with a stderr warning: a synthetic
    status would distort overall and uptime.

    Keystone is checked by timing ``conn.authorize()`` (the initial token
    issuance). If that fails, no token exists, so every dependent service is
    reported "down" with latency 0 (never attempted).
    """
    now_fn = now_fn or _utc_now_iso
    if services is None:
        services = ("keystone",) + DEPENDENT_SERVICES

    # The dependent services we will actually probe: configured order, keystone
    # excluded (it is the auth check), unregistered names dropped with a warning.
    probes = _service_probes(conn)
    dependents = []
    for name in services:
        if name == "keystone":
            continue
        if name in probes:
            dependents.append(name)
        else:
            print(
                f"api_health_check: no registered checker for '{name}'; "
                f"skipping (not included in health.json)",
                file=sys.stderr,
            )

    # keystone: time the token issuance.
    results = {"keystone": _probe(conn.authorize, now_fn, warn_ms)}
    auth_ok = results["keystone"]["status"] != "down"
    # Dependent services: one timed read-only GET each.
    for name in dependents:
        if auth_ok:
            results[name] = _probe(probes[name], now_fn, warn_ms)
        else:
            results[name] = _result("down", 0, now_fn())

    return {
        "timestamp": now_fn(),
        "overall": _overall(results),
        "services": results,
    }


def build_connection():
    """Build a real openstacksdk Connection from OS_* environment variables.

    Imported here (not at module top level) so the module remains importable in
    test/dev environments without openstacksdk. ``openstack.connect()`` reads
    the standard ``OS_*`` environment variables (``cloud='envvars'`` default).
    openstacksdk ships in the image as a python-openstackclient dependency, so
    it is intentionally NOT added to any requirements file. ``api_timeout``
    bounds each request (see API_TIMEOUT_SECONDS).
    """
    import openstack  # noqa: PLC0415 - lazy import; see docstring

    return openstack.connect(api_timeout=API_TIMEOUT_SECONDS)


def main(argv=None) -> int:
    """Build the real connection, run checks, print the document on stdout.

    Exit 0 even when services are down -- producing the report IS the success.
    Exit nonzero only on an internal error (e.g. openstacksdk missing or the
    connection factory raising before any check), so the wrapper can fall back
    to a synthetic all-down document.
    """
    warn_ms = parse_warn_ms(os.environ.get("HEALTH_LATENCY_WARN_MS"))
    services = parse_rally_services(os.environ.get("RALLY_SERVICES"))
    try:
        conn = build_connection()
    except Exception as exc:  # noqa: BLE001 - SDK missing / unbuildable connection
        print(f"api_health_check: failed to build connection: {exc}", file=sys.stderr)
        return 1

    document = run_checks(conn, warn_ms=warn_ms, services=services)
    json.dump(document, sys.stdout)
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
