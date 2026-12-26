# Build the all-down health document published when api_health_check.py fails
# or emits invalid JSON. Invoked by health_check.sh as:
#   jq -n -f health_fallback_filter.jq --arg ts <ts> --arg raw <RALLY_SERVICES> --arg default <list>
#
# The service set honors RALLY_SERVICES like the checker itself (keystone
# always present) by the rules of os_helpers.sh::parse_rally_services and
# api_health_check.py::parse_rally_services -- keep the three in sync. Object
# construction dedupes keys.
#
# The allowlist filter runs BEFORE choosing raw vs default: otherwise an
# all-invalid RALLY_SERVICES would underreport the outage as keystone-only.

def normalize:
  split(",")
  | map(gsub("\\s"; "") | ascii_downcase)
  | map(select(length > 0 and test("\\A[a-z0-9_-]+\\z")));

(($raw | normalize) as $named
    | if ($named | length) > 0 then $named else ($default | normalize) end) as $names
| {
    timestamp: $ts,
    overall: "down",
    services: (
        ["keystone"] + $names
        | map({(.): {status: "down", latency_ms: 0, checked_at: $ts}})
        | add
    )
  }
