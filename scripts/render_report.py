#!/usr/bin/env python3
"""Render a self-contained, dashboard-themed HTML report for one Rally service.

This renderer:

  * reads the ``rally task results`` JSON we already persist as
    ``<RUN_DIR>/<service>.json`` (the "old-json-results" exporter shape: a list
    of workloads, each ``{key:{name,description,pos,kw}, result:[...], sla:[...],
    hooks:[...], load_duration, full_duration, created_at}``);
  * aggregates each workload into a small, render-ready payload; and
  * emits a tiny HTML shell that embeds that payload in a non-executable
    ``<script type="application/json">`` block and pulls the dashboard's own
    theme cascade plus ``report.css`` / ``report.js`` / vendored Chart.js by
    RELATIVE path (``../../`` -> dashboard root via the /dashboard/runs symlink).

Keep every asset same-origin and add no inline executable script: the report is
served under the dashboard's one strict Content-Security-Policy.

Usage:
    render_report.py <results.json> <output.html> --service <name> --timestamp <ts>

Exit status is 0 for any results file (a malformed/empty one still yields a valid
empty-state report so the dashboard link never 404s) and 1 when the output
cannot be written.
"""
from __future__ import annotations

import argparse
import html
import json
import math
import re
import sys
from pathlib import Path
from typing import Any


def _to_float(value: Any) -> float:
    """Coerce a Rally numeric field to float, defaulting to 0.0 defensively."""
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _as_dict(value: Any) -> dict[str, Any]:
    """Return value if it is a dict, else {}.

    Guards every nested ``.get`` against a truthy-but-non-dict shape (a crashed
    or partial task can leave ``key``/``kw``/``runner`` as a string or list). A
    bare ``value or {}`` is NOT enough: a non-empty string/list is truthy and
    would survive, then raise AttributeError on the next ``.get``.
    """
    return value if isinstance(value, dict) else {}


def _as_list(value: Any) -> list[Any]:
    """Return value if it is a list, else [] (see _as_dict)."""
    return value if isinstance(value, list) else []


def _percentile(sorted_values: list[float], pct: float) -> float:
    """Nearest-rank percentile (0 < pct <= 100) over a non-empty sorted list."""
    return sorted_values[math.ceil(pct / 100.0 * len(sorted_values)) - 1]


def _duration_stats(durations: list[float]) -> dict[str, float]:
    """min/max/avg/median/p90/p95 over per-iteration total durations."""
    if not durations:
        return {"min": 0.0, "max": 0.0, "avg": 0.0, "median": 0.0, "p90": 0.0, "p95": 0.0}
    ordered = sorted(durations)
    n = len(ordered)
    return {
        "min": ordered[0],
        "max": ordered[-1],
        "avg": sum(ordered) / n,
        "median": _percentile(ordered, 50),
        "p90": _percentile(ordered, 90),
        "p95": _percentile(ordered, 95),
    }


def _atomic_breakdown(results: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Aggregate per-atomic-action durations across iterations.

    Rally's old-json-results atomic_actions is an ordered ``{name: duration}``
    map per iteration. We preserve first-seen order and report count/avg/min/max.
    """
    buckets: dict[str, list[float]] = {}
    for item in results:
        for name, dur in _as_dict(item.get("atomic_actions")).items():
            buckets.setdefault(name, []).append(_to_float(dur))
    return [
        {
            "name": name,
            "count": len(vals),
            "avg": sum(vals) / len(vals),
            "min": min(vals),
            "max": max(vals),
        }
        for name, vals in buckets.items()
    ]


def _error_samples(results: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Collect distinct iteration errors as {type, message, traceback, count}.

    A Rally iteration error is ``[type, message, traceback]``; older/edge shapes
    may carry fewer elements, so every index is read defensively. Distinct
    errors are keyed by (type, message) and counted.
    """
    seen: dict[tuple[str, str], dict[str, Any]] = {}
    for item in results:
        err = item.get("error")
        if not isinstance(err, list) or not err:
            continue
        etype = str(err[0])
        message = str(err[1]) if len(err) > 1 else etype
        traceback = str(err[2]) if len(err) > 2 else ""
        key = (etype, message)
        if key not in seen:
            sample = {"type": etype, "message": message, "traceback": traceback, "count": 0}
            seen[key] = sample
        seen[key]["count"] += 1
    return list(seen.values())


def _scenario_payload(workload: dict[str, Any]) -> dict[str, Any]:
    """Normalize one Rally workload into the render-ready scenario shape."""
    key = _as_dict(workload.get("key"))
    name = str(key.get("name") or "unknown")
    cls, _, method = name.partition(".")
    results = _as_list(workload.get("result"))
    result_dicts = [r for r in results if isinstance(r, dict)]
    durations = [_to_float(r.get("duration")) for r in result_dicts]
    error_samples = _error_samples(result_dicts)

    sla_dicts = [s for s in _as_list(workload.get("sla")) if isinstance(s, dict)]

    kw = _as_dict(key.get("kw"))
    runner = _as_dict(kw.get("runner"))
    runner_type = str(runner.get("type") or "unknown")

    return {
        "name": name,
        "cls": cls or name,
        "method": method or name,
        "description": str(key.get("description") or ""),
        "load_duration": _to_float(workload.get("load_duration")),
        "full_duration": _to_float(workload.get("full_duration")),
        "iterations": len(results),
        "runner": runner_type,
        "errors": sum(s["count"] for s in error_samples),
        "hooks": len(_as_list(workload.get("hooks"))),
        "sla_passed": all(s.get("success") for s in sla_dicts),
        "sla": [
            {
                "criterion": str(s.get("criterion") or ""),
                "success": bool(s.get("success")),
                "detail": str(s.get("detail") or ""),
            }
            for s in sla_dicts
        ],
        "duration_stats": _duration_stats(durations),
        "durations": durations,
        "atomics": _atomic_breakdown(result_dicts),
        "error_samples": error_samples,
        "config": kw,
    }


def build_payload(
    raw: Any, service: str, timestamp: str, error: str = "", error_code: str = ""
) -> dict[str, Any]:
    """Build the full report payload from parsed ``rally task results`` JSON.

    ``error_code`` (e.g. ``task_failed_to_start``, the same code build_summary
    writes) and ``error`` (its detail, e.g. the task-log tail) describe a
    service-level failure; report.js shows them on the overview.
    """
    scenarios = [_scenario_payload(w) for w in _as_list(raw) if isinstance(w, dict)]
    payload: dict[str, Any] = {"service": service, "timestamp": timestamp, "scenarios": scenarios}
    if error_code:
        payload["error_code"] = error_code
    if error:
        payload["error"] = error
    return payload


def _embed_json(data: dict[str, Any]) -> str:
    """Serialize for a ``<script type="application/json">`` block.

    Escapes the characters that could close the script element or be reparsed as
    markup; JSON.parse decodes the \\uXXXX escapes back transparently.
    """
    text = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    return (
        text.replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("&", "\\u0026")
        .replace(" ", "\\u2028")
        .replace(" ", "\\u2029")
    )


# Cache-buster for report.css/report.js (served with max-age=300), same
# date-plus-letter scheme as index.html's ?v= strings. Bump it whenever either
# file changes so a fresh report shell never pairs with a stale script.
ASSET_VERSION = "20261226b"

# Compact rally run timestamp (also the run-directory name); KEEP IN SYNC with
# serve.py RUN_REPORT_RE, dashboard/js/status.js RUN_TIMESTAMP_RE and backfill_reports.sh TS_RE.
_RUN_TS_RE = re.compile(r"([0-9]{4})([0-9]{2})([0-9]{2})T([0-9]{2})([0-9]{2})([0-9]{2})Z")


def render_html(payload: dict[str, Any]) -> str:
    """Render the self-contained HTML shell around the embedded payload.

    Asset paths are RELATIVE (``../../``): a report lives at
    ``/runs/<ts>/<service>.html`` and the browser resolves ``../../style.css`` to
    the dashboard root, which keeps the page working behind a sub-path reverse
    proxy (no absolute ``/style.css`` assumption) and matches index.html's own
    relative-path convention.
    """
    service = html.escape(payload["service"])
    raw_ts = payload["timestamp"]
    back_href = "../../index.html"
    m = _RUN_TS_RE.fullmatch(raw_ts)
    if m:
        # 20260220T143021Z -> 2026-02-20 14:30:21 UTC; other values as-is.
        y, mo, d, h, mi, sec = m.groups()
        readable = f"{y}-{mo}-{d} {h}:{mi}:{sec} UTC"
        # The link carries the run timestamp for the dashboard's run permalink
        # (#run=<ts>, which pins that run). Only a real run id (which
        # the regex limits to digits, "T" and "Z") is put in the link.
        back_href += f"#run={raw_ts}"
    else:
        readable = raw_ts
    timestamp = html.escape(readable)
    data_block = _embed_json(payload)
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Rally Report &middot; {service} &middot; {timestamp}</title>
<link rel="icon" type="image/svg+xml" href="../../themes/default/favicon.svg">
<link rel="stylesheet" href="../../themes/default/tokens.css">
<link rel="stylesheet" href="../../style.css">
<link rel="stylesheet" class="custom-theme-css" href="../../themes/custom/tokens.css">
<link rel="stylesheet" class="custom-theme-css" href="../../themes/custom/overrides.css">
<link rel="stylesheet" href="../../report.css?v={ASSET_VERSION}">
<script type="application/json" id="rally-report-data">{data_block}</script>
<script src="../../vendor/chart.umd.min.js"></script>
<script src="../../report.js?v={ASSET_VERSION}" defer></script>
</head>
<body class="report-body">
<header class="report-header">
<a class="report-back" href="{back_href}">&larr; Dashboard</a>
<div class="report-title">
<span class="report-service">{service}</span>
<span class="report-timestamp">{timestamp}</span>
</div>
</header>
<div class="report-layout">
<nav class="report-nav" id="reportNav" aria-label="Report navigation"></nav>
<main class="report-main" id="reportMain"></main>
</div>
</body>
</html>
"""


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Render a themed Rally HTML report.")
    parser.add_argument("results", help="Path to the rally task results JSON file")
    parser.add_argument("output", help="Path to write the HTML report to")
    parser.add_argument("--service", default="", help="Service name (e.g. nova)")
    parser.add_argument("--timestamp", default="", help="Run timestamp (UTC)")
    parser.add_argument("--error", default="", help="Service-level failure detail to display")
    parser.add_argument("--error-code", default="", help="Service-level failure code (e.g. task_failed_to_start)")
    args = parser.parse_args(argv)

    raw: Any = []
    try:
        with open(args.results, encoding="utf-8") as fh:
            raw = json.load(fh)
    except (OSError, ValueError) as exc:
        # Best effort: a crashed task leaves non-JSON or no file. Emit an
        # empty-state report so the dashboard "Full Rally report" link still
        # resolves instead of 404ing.
        print(f"render_report: could not parse {args.results}: {exc}", file=sys.stderr)

    try:
        output = render_html(build_payload(raw, args.service, args.timestamp, args.error, args.error_code))
    except Exception as exc:  # noqa: BLE001 -- best effort; never 404 the link
        # build_payload/render_html are defensive, but an unforeseen result
        # shape must still not abort the run with no report. Fall back to an
        # empty-state report (which is built from a known-good empty list).
        print(f"render_report: render failed for {args.results}: {exc}", file=sys.stderr)
        output = render_html(build_payload([], args.service, args.timestamp, args.error, args.error_code))
    out_path = Path(args.output)
    tmp = out_path.with_suffix(out_path.suffix + ".tmp")
    try:
        # errors="replace": undecodable argv bytes reach Python as lone
        # surrogates (as can \udcXX escapes in the results JSON); a strict
        # UTF-8 write would raise and leave no report, so write them as "?".
        tmp.write_text(output, encoding="utf-8", errors="replace")
        tmp.replace(out_path)
    except Exception as exc:  # noqa: BLE001 -- report the failure, leave no .tmp
        print(f"render_report: could not write {args.output}: {exc}", file=sys.stderr)
        tmp.unlink(missing_ok=True)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
