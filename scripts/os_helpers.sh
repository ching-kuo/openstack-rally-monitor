#!/usr/bin/env bash
# ==============================================================================
# Shared helpers (source-only)
# ==============================================================================
# Sourced by every entry script but entrypoint.sh (and by rgw_helpers.sh) so the service-set
# parsing, the lock paths, the run-as-rally guard, curl_config_quote, the
# cleanup_metrics.json seed and the OpenStack list -> validate -> filter path
# (os_list_rally_resources) each exist exactly once.

# The monitored service set is configurable via RALLY_SERVICES (comma-separated).
# parse_rally_services normalizes it (strip all whitespace/lowercase/drop-empties/dedupe, then
# drop any token not matching the ^[a-z0-9_-]+$ allowlist, order preserved);
# the same parsing rules are mirrored in api_health_check.py's
# parse_rally_services and health_fallback_filter.jq (health_check.sh's
# all-down fallback) -- keep the three in sync. The allowlist is
# path-traversal hardening: service names index rally/scenarios/<name>.yaml and
# runs/<ts>/<name>.html, so a token like "../etc" must never survive.
DEFAULT_RALLY_SERVICES="keystone,nova,neutron,glance,cinder,swift"

parse_rally_services() {
    # Print the normalized form of $1, one service per line. Falls back to the
    # default when nothing survives (unset, empty, or every token dropped).
    local out
    out=$(printf '%s' "${1:-}" | tr ',' '\n' | tr '[:upper:]' '[:lower:]' \
        | awk '{ gsub(/[[:space:]]/, ""); if ($0 ~ /^[a-z0-9_-]+$/ && !seen[$0]++) print }')
    [[ -n "${out}" ]] || out=$(printf '%s' "${DEFAULT_RALLY_SERVICES}" | tr ',' '\n')
    printf '%s\n' "${out}"
}

# The Rally run lock: held by run_tests.sh for a whole run and by
# purge_orphans.sh --confirm for a whole purge. init_state.sh creates it (as
# rally) at every boot, because purge_orphans.sh opens it read-only and
# refuses when it is missing. One setting for all of them (override only for
# tests or a non-standard layout; it is passed to cron via /rally/rally_env).
RALLY_RUN_LOCK_FILE="${RALLY_RUN_LOCK_FILE:-/rally/logs/rally-run.lock}"
# The health_check.sh and cleanup_monitor.sh single-instance locks, defined
# here so init_state.sh can heal them at boot. The env overrides are TEST-ONLY
# (the suites run outside the container), not user configuration: unlike
# RALLY_RUN_LOCK_FILE they are not exported to cron via rally_env.
HEALTH_LOCKFILE="${HEALTH_LOCKFILE:-/rally/logs/rally-health.lock}"
CLEANUP_LOCK_FILE="${CLEANUP_LOCK_FILE:-/rally/logs/rally-cleanup.lock}"
# announce.sh's state lock (not an env override; it follows RESULTS_DIR).
# shellcheck disable=SC2034  # used by announce.sh and init_state.sh
ANNOUNCE_LOCK_FILE="${RESULTS_DIR:-/results}/.announce.lock"

# jq predicate over a run summary: true when the run is all green. Used by
# announce.sh (auto-clear) and run_lib.sh::record_smoke_result (uptime, notify).
# The empty-services and .error checks guard against the deployment_setup_failed
# summary shape (services: {}, error: "deployment_setup_failed") — `jq all(...)`
# returns true on empty input, which would silently erase the very banner the
# operator posted to explain the failure. KEEP IN SYNC with
# exporter/rally_exporter.py and dashboard/js/status.js via testdata/run_status_cases.json.
# shellcheck disable=SC2034  # used by announce.sh and run_lib.sh
ALL_GREEN_PREDICATE='
    (.services | length) > 0
    and (.error // null) == null
    and ([.services[].status] | any(. == "passed") and all(. == "passed" or . == "skipped"))
'

# Escape a value for a double-quoted curl config string (backslash, quote,
# newline), so it cannot end the string or start another directive. notify.sh
# and rgw_helpers.sh hand secrets to curl as `-K <(printf 'key = "%s"\n' ...)`
# because argv is readable by any local user via /proc/<pid>/cmdline.
curl_config_quote() {
    local v="${1//\\/\\\\}"
    v="${v//\"/\\\"}"
    printf '%s' "${v//$'\n'/\\n}"
}

# Usage (at a script's top level, not inside a function): reexec_as_rally "$@"
# Re-execute the calling script (BASH_SOURCE[1], made absolute) with the given
# args as the rally user when started as root, e.g. a `docker exec` without
# `-u rally`. A root run would create root-owned locks and state files (cron
# runs as rally and could no longer write them, failing silently) and would
# run as root in the first place. No-op for any other user, or where no rally
# account exists (local dev). su without --login keeps the caller's
# environment and directory.
reexec_as_rally() {
    [[ "${EUID}" -eq 0 ]] || return 0
    id rally >/dev/null 2>&1 || return 0
    local self
    self="$(cd "$(dirname "${BASH_SOURCE[1]}")" && pwd)/$(basename "${BASH_SOURCE[1]}")"
    echo "NOTE: $(basename "${self}") started as root; re-running as the rally user (use docker exec -u rally)" >&2
    exec su -s /bin/bash rally -c "$(printf '%q ' "${self}" "$@")"
}

# 0 when <service> is monitored: in the normalized RALLY_SERVICES set
# (keystone always). Callers use it only to judge a missing catalog endpoint;
# every resource type is scanned regardless, because one service's scenarios
# leave orphans in another's (nova contexts create c_rally_* networks/routers).
os_service_monitored() {
    [[ "$1" == "keystone" ]] && return 0
    grep -Fxq -- "$1" <<< "$(parse_rally_services "${RALLY_SERVICES:-}")"
}

# Run `<cmd...> -f json` and store "<id>\t<name>" for every s_rally_*/c_rally_*
# entry in the variable named $1. Returns 0 on success, 2 when the service has
# no endpoint in the catalog, 1 when the call fails or its output is not a
# JSON array (so a failure never reads as "0 orphans"). A 2 is "not
# applicable" only for a service outside RALLY_SERVICES; for a monitored one
# it usually means a wrong OS_INTERFACE/OS_REGION_NAME and callers count it
# as an error (os_service_monitored). OS_LIST_LAST_ERROR holds the first line
# of stderr from the call.
OS_LIST_LAST_ERROR=""
os_list_rally_resources() {
    local __out_var="$1"; shift
    local __err_file __json __rows __rc=0
    __err_file=$(mktemp)
    __json=$("$@" -f json 2>"${__err_file}") || __rc=$?
    # shellcheck disable=SC2034  # read by the sourcing scripts
    OS_LIST_LAST_ERROR=$(head -1 "${__err_file}")
    if [[ "${__rc}" -ne 0 ]] \
            && grep -Eiq 'endpoint for .* not found|EndpointNotFound|Could not find requested endpoint' "${__err_file}"; then
        rm -f "${__err_file}"
        return 2
    fi
    rm -f "${__err_file}"
    [[ "${__rc}" -eq 0 ]] || return 1
    __rows=$(_os_rally_rows "${__json}") || return 1
    printf -v "${__out_var}" '%s' "${__rows}"
}

# One jq pass that validates the shape (non-array output fails) and prints
# "<id>\t<name>" per s_rally_*/c_rally_* entry. A null/missing Name counts as ""
# (no match). A matching entry whose ID is not a non-empty ^[A-Za-z0-9_-]+$ string fails the WHOLE listing: an empty ID would make
# bash `read` (IFS=tab collapses a leading tab) shift the name into the ID
# column, and a partial snapshot must never pass as complete. @tsv escapes
# tabs/newlines inside names, so the name column cannot leak either.
_os_rally_rows() {
    jq -r '
        if type != "array" then error("not a JSON array") else . end
        | .[]
        | ((.Name // "") | tostring) as $name
        | select($name | test("^[sc]_rally_"))
        # \A..\z: jq `$` would also accept "id\n".
        | if (.ID | type) == "string" and (.ID | test("\\A[A-Za-z0-9_-]+\\z"))
          then [.ID, $name] | @tsv
          else error("invalid ID for \($name)") end
    ' <<< "$1" 2>/dev/null
}

# Write the "no scan yet" cleanup_metrics.json seed to $1, atomically, unless
# the file exists. Returns 0 when it seeded, 1 when the file was present. One
# definition for init_state.sh (boot) and run_lib.sh (publish safety net). A
# seed is a healthy "nothing scanned yet" state; the exporter treats a
# missing or corrupt file as a failed scan.
seed_cleanup_metrics() {
    local file="$1"
    [[ -f "${file}" ]] && return 1
    cat > "${file}.tmp" <<'EOF_CLEANUP_SEED'
{
    "timestamp": "waiting_for_first_run",
    "cleanup_failed": 0,
    "context_cleanup_warning": 0,
    "openstack_scan_status": "ok",
    "openstack_scan_errors": 0,
    "rgw_scan_status": "skipped",
    "rgw_scan_errors": 0,
    "rgw_orphaned_users": 0,
    "rgw_orphaned_buckets": 0,
    "rgw_orphaned_objects": 0,
    "rgw_rally_owned_orphans": 0,
    "rgw_unknown_owner_orphans": 0,
    "orphaned_resources": {},
    "context_orphaned_resources": {},
    "details": {},
    "context_details": {}
}
EOF_CLEANUP_SEED
    mv "${file}.tmp" "${file}"
}
