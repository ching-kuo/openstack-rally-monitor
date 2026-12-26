"""Node-driven contract tests for pure helpers in dashboard/report.js.

report.js is a classic script without exports, so each test runs its whole
source followed by a snippet. It only renders when there is a `document`, so
loading it under node defines the functions and does nothing else.
"""
import json
from pathlib import Path

from node_testlib import assert_cases, requires_node, run_script

REPORT_JS = Path(__file__).resolve().parent / "report.js"

pytestmark = requires_node


def _eval_json(call: str):
    return json.loads(
        run_script(f"{REPORT_JS.read_text()}\nprocess.stdout.write(JSON.stringify({call}));")
    )


# --- scenarioStatus ---------------------------------------------------------

SCENARIO_STATUS_CASES = [
    ("passed", "{iterations:2,errors:0,sla_passed:true}", "passed"),
    ("failed-on-errors", "{iterations:2,errors:1,sla_passed:true}", "failed"),
    ("failed-on-sla", "{iterations:2,errors:0,sla_passed:false}", "failed"),
    ("failed-on-zero-iterations", "{iterations:0,errors:0,sla_passed:true}", "failed"),
    ("failed-on-nullish", "null", "failed"),
]


def test_scenario_status():
    """All cases in one node run; the ids keep a failure readable."""
    args = ",".join(arg for _, arg, _ in SCENARIO_STATUS_CASES)
    out = _eval_json(f"[{args}].map((s) => scenarioStatus(s))")
    assert_cases([(case_id, expected) for case_id, _, expected in SCENARIO_STATUS_CASES], out)


# --- groupScenarios ---------------------------------------------------------

def test_group_scenarios_orders_and_indexes():
    scenarios = (
        '[{"cls":"NovaFlavors","method":"list_flavors"},'
        '{"cls":"NovaServers","method":"boot_and_delete"},'
        '{"cls":"NovaFlavors","method":"create_flavor"}]'
    )
    groups = _eval_json(f"groupScenarios({scenarios})")
    assert [g["cls"] for g in groups] == ["NovaFlavors", "NovaServers"]
    # First-seen class order; scenarios keep their original payload index.
    flavors = groups[0]["scenarios"]
    assert [s["method"] for s in flavors] == ["list_flavors", "create_flavor"]
    assert [s["_idx"] for s in flavors] == [0, 2]
    assert groups[1]["scenarios"][0]["_idx"] == 1


def test_group_scenarios_defaults_missing_class():
    groups = _eval_json('groupScenarios([{"method":"x"}])')
    assert groups[0]["cls"] == "unknown"


# --- formatSeconds / atomicBars --------------------------------------------

def test_format_seconds():
    assert _eval_json("formatSeconds(2.2614)") == "2.261 s"
    assert _eval_json('formatSeconds("nope")') == "0.000 s"


def test_atomic_bars_shapes_chart_data():
    atomics = '[{"name":"nova.boot","avg":20.5},{"name":"nova.delete","avg":9}]'
    out = _eval_json(f"atomicBars({atomics})")
    assert out["labels"] == ["nova.boot", "nova.delete"]
    assert out["data"] == [20.5, 9]


# --- errorHeading -----------------------------------------------------------

def test_error_heading_is_generic_with_the_code_when_there_is_one():
    assert _eval_json('errorHeading({error_code: "task_failed_to_start", error: "x"})') == (
        "Service error: task_failed_to_start"
    )
    assert _eval_json('errorHeading({error: "x"})') == "Service error"


# --- routing: parseHash / selectionHash / initialSelection -----------------

def test_parse_hash_routes_known_views():
    out = _eval_json(
        '["#overview","#input","#scenario=1","#scenario=2","#scenario=x","","#junk"]'
        ".map((h) => parseHash(h, 2))",
    )
    assert out == [
        {"view": "overview"},
        {"view": "input"},
        {"view": "scenario", "idx": 1},
        None,  # out of range for 2 scenarios
        None,
        None,
        None,
    ]


def test_selection_hash_round_trips_through_parse_hash():
    out = _eval_json(
        "[{view:'overview'},{view:'input'},{view:'scenario',idx:3}]"
        ".map((s) => parseHash(selectionHash(s), 5))",
    )
    assert out == [{"view": "overview"}, {"view": "input"}, {"view": "scenario", "idx": 3}]


def _initial(scenarios_js: str):
    return _eval_json(f"initialSelection({scenarios_js})")


def test_initial_selection_opens_first_failed_scenario():
    scenarios = (
        "[{iterations:1,errors:0,sla_passed:true},"
        "{iterations:1,errors:2,sla_passed:true},"
        "{iterations:1,errors:0,sla_passed:false}]"
    )
    assert _initial(scenarios) == {"view": "scenario", "idx": 1}


def test_initial_selection_is_overview_when_all_passed_or_empty():
    assert _initial("[{iterations:1,errors:0,sla_passed:true}]") == {"view": "overview"}
    assert _initial("[]") == {"view": "overview"}


def test_route_for_falls_back_to_initial_selection():
    """Initial load and hashchange share one fallback, so Back to the original
    (hashless) entry shows the same view the page opened on."""
    out = _eval_json(
        "((sc) => [routeFor('', sc), routeFor('#input', sc), routeFor('#scenario=9', sc)])"
        "([{iterations:1,errors:0},{iterations:1,errors:1}])",
    )
    assert out == [
        {"view": "scenario", "idx": 1},
        {"view": "input"},
        {"view": "scenario", "idx": 1},
    ]
