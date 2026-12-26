#!/usr/bin/env bash
# ==============================================================================
# Backfill historical Rally HTML reports into the self-contained format
# ==============================================================================
# Before scripts/render_report.py, run_tests.sh produced each
# <RUN_DIR>/<service>.html with `rally task report`, whose AngularJS page loaded
# d3/nvd3/AngularJS from public CDNs. Under the strict Content-Security-Policy
# dashboard/serve.py now serves for EVERY response, those CDN scripts are
# blocked, so any PRE-UPGRADE report renders as broken raw {{...}} placeholders.
#
# entrypoint.sh runs this on every boot: it re-renders each such <service>.html
# from the persisted <service>.json with render_report.py.
#
# TS_RE and SVC_RE mirror serve.py's RUN_REPORT_RE and the RALLY_SERVICES
# allowlist, so we never descend into branding/ or emit a report the server
# would refuse to serve. KEEP IN SYNC, with init_state.sh's run-directory check too.
set -uo pipefail

RESULTS_DIR="${RESULTS_DIR:-/results}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# A root run would leave root-owned reports the rally user cannot replace.
source "${SCRIPT_DIR}/os_helpers.sh"
reexec_as_rally "$@"

readonly TS_RE='^[0-9]{8}T[0-9]{6}Z$'
readonly SVC_RE='^[a-z0-9_-]+$'
# Marker that identifies an already-migrated, self-contained report.
readonly NEW_MARKER='id="rally-report-data"'

backfilled=0
scanned=0
for dir in "${RESULTS_DIR}"/*/; do
    ts="$(basename "${dir}")"
    [[ "${ts}" =~ ${TS_RE} ]] || continue
    for json in "${dir}"*.json; do
        [[ -f "${json}" ]] || continue
        svc="$(basename "${json}" .json)"
        [[ "${svc}" =~ ${SVC_RE} ]] || continue
        # run_tests.sh's own bookkeeping files share the directory and the
        # name pattern but are not Rally results.
        # KEEP IN SYNC with the JSON files run_tests.sh writes into RUN_DIR:
        # run_lib.sh::build_summary (summary.json) and run_tests.sh::main
        # (task_args.json).
        case "${svc}" in
            summary|task_args)
                # Earlier backfills rendered these into junk reports. Remove
                # one only when its source JSON sits beside it (checked by the
                # loop) and it carries our data-block marker, so an operator's
                # own file is never touched.
                if grep -q "${NEW_MARKER}" "${dir}${svc}.html" 2>/dev/null; then
                    rm -f -- "${dir}${svc}.html"
                fi
                continue ;;
        esac
        html="${dir}${svc}.html"
        scanned=$((scanned + 1))
        # Skip reports already rendered in the self-contained format.
        if [[ -f "${html}" ]] && grep -q "${NEW_MARKER}" "${html}" 2>/dev/null; then
            continue
        fi
        if python3 "${SCRIPT_DIR}/render_report.py" "${json}" "${html}" \
                --service "${svc}" --timestamp "${ts}" 2>/dev/null; then
            backfilled=$((backfilled + 1))
        fi
    done
done

echo "backfill_reports: regenerated ${backfilled} of ${scanned} report(s) under ${RESULTS_DIR}"
