"""Shell-level tests for scripts/rgw_helpers.sh, including auto_purge_rgw."""

import json
import subprocess
from pathlib import Path

import pytest

from shell_testlib import BASE_PATH, BASH, write_curl_config_shim

SCRIPTS = Path(__file__).resolve().parent
ROOT = SCRIPTS.parent
HELPERS = SCRIPTS / "rgw_helpers.sh"
RUN_TESTS = SCRIPTS / "run_tests.sh"


def run_bash(script: str, env: dict | None = None) -> subprocess.CompletedProcess[str]:
    """Run `script` with a minimal environment: BASE_PATH plus only what the
    test sets. Never the developer's own, whose RGW_*/OS_* credentials could
    point the helpers at a live RGW or Keystone."""
    return subprocess.run(
        [BASH, "-c", script],
        cwd=str(ROOT),
        env={"PATH": BASE_PATH, **(env or {})},
        text=True,
        capture_output=True,
    )


@pytest.mark.parametrize("missing", [None, "RGW_ADMIN_URL", "RGW_ACCESS_KEY", "RGW_SECRET_KEY"])
def test_rgw_available_requires_all_credentials(missing):
    env = {
        "RGW_ADMIN_URL": "https://rgw.example.com/admin",
        "RGW_ACCESS_KEY": "access",
        "RGW_SECRET_KEY": "secret",
    }
    env.pop(missing, None)
    proc = run_bash(
        f"""
        set -euo pipefail
        source "{HELPERS}"
        rgw_available && echo yes || echo no
        """,
        env=env,
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == ("yes" if missing is None else "no")


def test_rgw_is_rally_owned_reads_timestamped_ledger(tmp_path):
    ledger = tmp_path / "rally_project_ids.log"
    ledger.write_text(
        "2026-04-05T00:00:00Z project-a swift\n"
        "2026-04-05T00:01:00Z project-b nova\n",
        encoding="utf-8",
    )
    proc = run_bash(
        f"""
        set -euo pipefail
        source "{HELPERS}"
        RGW_LEDGER_FILE="{ledger}"
        rgw_is_rally_owned project-b && echo yes || echo no
        """,
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == "yes"


def test_rgw_list_implicit_users_parses_paginated_keys_response():
    proc = run_bash(
        f"""
        set -euo pipefail
        source "{HELPERS}"

        calls=0
        rgw_curl() {{
            local body_var="$1" status_var="$2"
            calls=$((calls + 1))
            if [[ "${{calls}}" -eq 1 ]]; then
                printf -v "${{body_var}}" '%s' '{{"keys":["live$live","skip-me","orphan$orphan"],"truncated":true,"marker":"orphan$orphan"}}'
            else
                printf -v "${{body_var}}" '%s' '{{"keys":["next$next"],"truncated":false}}'
            fi
            printf -v "${{status_var}}" '%s' '200'
        }}

        rgw_list_implicit_users
        """,
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip().splitlines() == ["live$live", "orphan$orphan", "next$next"]


# ---------------------------------------------------------------------------
# auto_purge_rgw tests (function lives in rgw_helpers.sh, sourced by run_tests.sh)
# ---------------------------------------------------------------------------

def test_auto_purge_rgw_skips_when_not_configured(tmp_path):
    proc = run_bash(
        f"""
        set -euo pipefail
        source "{RUN_TESTS}"
        auto_purge_rgw
        """,
        env={"RESULTS_DIR": str(tmp_path)},
    )
    assert proc.returncode == 0, proc.stderr
    # Should not print any purge log line
    assert "Auto-purging" not in proc.stdout


def _auto_purge(tmp_path: Path, ledger_project: str = "proj-aaa", *,
                scan_end: str = "return 0", delete_rc: int = 0) -> str:
    """Run auto_purge_rgw with one orphan, proj-aaa$proj-aaa, and
    ledger_project in the ledger. scan_end is how the stubbed scan ends;
    delete_rc is what rgw_delete_user returns. Returns stdout, which ends with
    "DELETED=<uid>:<purge-data>," for each delete call."""
    (tmp_path / "rally_project_ids.log").write_text(
        f"2026-04-05T00:00:00Z {ledger_project} swift\n")
    proc = run_bash(
        f"""
        set -euo pipefail
        source "{RUN_TESTS}"

        rgw_find_orphaned_users() {{ printf '%s\\n' 'proj-aaa$proj-aaa'; {scan_end}; }}
        deleted_users=""
        rgw_delete_user() {{ deleted_users="${{deleted_users}}$1:${{2:-false}},"; return {delete_rc}; }}

        auto_purge_rgw

        echo "DELETED=${{deleted_users}}"
        """,
        env={
            "RESULTS_DIR": str(tmp_path),
            "RGW_ADMIN_URL": "https://rgw.example.com/admin",
            "RGW_ACCESS_KEY": "ak",
            "RGW_SECRET_KEY": "sk",
        },
    )
    assert proc.returncode == 0, proc.stderr
    return proc.stdout


def test_auto_purge_rgw_deletes_rally_owned_orphans_with_purge_data(tmp_path):
    out = _auto_purge(tmp_path)
    # Buckets go with the user (purge-data), never by bare bucket name.
    assert out.endswith("\nDELETED=proj-aaa$proj-aaa:true,\n")
    assert "purged=1" in out


@pytest.mark.parametrize("ledger_project", ["proj-aa", "proj-aaa-2", "other"])
def test_auto_purge_rgw_skips_unknown_owner(tmp_path, ledger_project):
    out = _auto_purge(tmp_path, ledger_project)
    assert out.endswith("\nDELETED=\n")
    assert "skipped_unknown=1" in out


def test_auto_purge_rgw_counts_failed_user_deletion(tmp_path):
    out = _auto_purge(tmp_path, delete_rc=1)
    assert "deletion FAILED" in out
    assert "purged=0 failed=1" in out


def test_auto_purge_rgw_does_not_count_an_absent_user(tmp_path):
    out = _auto_purge(tmp_path, delete_rc=2)
    assert "already absent" in out
    assert "purged=0 failed=0" in out


def test_auto_purge_rgw_fails_closed_on_inconclusive_scan(tmp_path):
    """Any inconclusive Keystone lookup skips the whole purge, even for an
    orphan the ledger vouches for."""
    out = _auto_purge(tmp_path, scan_end="RGW_LAST_FIND_ERRORS=2")
    assert "skipping auto-purge (fail-closed)" in out
    assert out.endswith("\nDELETED=\n")


def test_auto_purge_rgw_skips_when_scan_fails(tmp_path):
    out = _auto_purge(tmp_path, scan_end="return 1")
    assert "RGW orphan scan failed; skipping auto-purge" in out
    assert out.endswith("\nDELETED=\n")


# ---------------------------------------------------------------------------
# rgw_delete_user request shape
# ---------------------------------------------------------------------------

def _delete_user(status: str, purge: str) -> subprocess.CompletedProcess[str]:
    return run_bash(
        f"""
        set -euo pipefail
        source "{HELPERS}"
        rgw_curl() {{
            local body_var="$1" status_var="$2"
            shift 2
            echo "CURL $*"
            echo "TIMEOUT=${{RGW_CURL_TIMEOUT}}"
            printf -v "${{body_var}}" '%s' ''
            printf -v "${{status_var}}" '%s' '{status}'
        }}
        rgw_delete_user 'p$p' {purge} && echo RC=0 || echo RC=$?
        """
    )


def test_rgw_delete_user_purge_data_flag_and_long_timeout():
    proc = _delete_user("200", "true")
    assert "CURL DELETE /user uid=p$p format=json purge-data=true" in proc.stdout
    assert "TIMEOUT=600" in proc.stdout
    assert "RC=0" in proc.stdout
    proc = _delete_user("200", "")
    assert "CURL DELETE /user uid=p$p format=json\n" in proc.stdout
    assert "TIMEOUT=30" in proc.stdout


def test_rgw_delete_user_404_is_distinct_and_logged():
    # 404 = nothing deleted: a distinct code so callers do not count it.
    proc = _delete_user("404", "true")
    assert "RC=2" in proc.stdout
    assert "already absent (HTTP 404)" in proc.stderr


def test_rgw_delete_user_conflict_fails():
    # RGW refuses (409) to drop a user that still owns buckets without
    # purge-data -- the fail-closed path for empty unknown-owner orphans.
    proc = _delete_user("409", "")
    assert "RC=1" in proc.stdout


# ---------------------------------------------------------------------------
# Responses of the real listing, existence check and delete (rgw_curl stubbed)
# ---------------------------------------------------------------------------

def _call_with_responses(call: str, *responses: tuple) -> subprocess.CompletedProcess[str]:
    """Run `call` with rgw_curl answering from `responses`, one per request:
    ("<HTTP status>", "<body>"), or (<curl exit code>,) for a failed request."""
    cases = ""
    for i, (status, *body) in enumerate(responses, 1):
        if isinstance(status, int):
            answer = f"RGW_LAST_CURL_RC={status}; return 1"
        else:
            answer = (f"printf -v \"$1\" '%s' '{body[0]}'; "
                      f"printf -v \"$2\" '%s' '{status}'")
        cases += f"{i}) {answer} ;;\n"
    return run_bash(
        f"""
        set -euo pipefail
        source "{HELPERS}"
        calls=0
        rgw_curl() {{
            calls=$((calls + 1))
            echo "CURL ${{*:3}}" >&2
            case "$calls" in
            {cases}
            esac
        }}
        {call} && echo RC=0 || echo RC=$?
        """
    )


def test_bucket_listing_follows_pages_and_reads_stats():
    page1 = {"buckets": [{"bucket": "b1", "tenant": "p",
                          "usage": {"rgw.main": {"num_objects": 3}}}],
             "truncated": True, "marker": "b1"}
    page2 = {"buckets": [{"bucket": "b2", "tenant": "p", "usage": {}}], "truncated": False}
    proc = _call_with_responses("rgw_list_user_buckets 'p$p'",
                                ("200", json.dumps(page1)), ("200", json.dumps(page2)))
    listing, _, rc = proc.stdout.strip().rpartition("\n")
    assert rc == "RC=0", proc.stderr
    assert [(b["name"], b["num_objects"]) for b in json.loads(listing)] == [("b1", 3), ("b2", 0)]
    requests = proc.stderr.splitlines()
    assert "uid=p$p stats=true" in requests[0] and "marker=" not in requests[0]
    assert "marker=b1" in requests[1]


def test_bucket_listing_of_an_absent_user_is_empty():
    proc = _call_with_responses("rgw_list_user_buckets 'p$p'", ("404", ""))
    assert proc.stdout.split() == ["[]", "RC=0"], proc.stderr


@pytest.mark.parametrize("responses", [
    pytest.param([("500", "")], id="http-error"),
    pytest.param([(7,)], id="curl-failure"),
    pytest.param([("200", '{"buckets":[],"truncated":true}')], id="truncated-without-marker"),
    pytest.param([("200", '{"buckets":[{"bucket":"b1","tenant":"p"}],"truncated":true}'),
                  ("500", "")], id="second-page-fails"),
])
def test_bucket_listing_failure_prints_no_partial_list(responses):
    proc = _call_with_responses("rgw_list_user_buckets 'p$p'", *responses)
    assert proc.stdout.split() == ["RC=1"], proc.stderr


@pytest.mark.parametrize(("response", "rc"), [
    (("200", "{}"), 0), (("404", ""), 1), (("500", ""), 2), ((28,), 2),
])
def test_user_exists_only_a_404_means_gone(response, rc):
    proc = _call_with_responses("rgw_user_exists 'p$p'", response)
    assert proc.stdout.strip() == f"RC={rc}", proc.stderr


@pytest.mark.parametrize(("curl_exit", "rc"), [(28, 3), (7, 1)])
def test_delete_timeout_is_distinct_from_other_curl_failures(curl_exit, rc):
    # After a timeout RGW may still be deleting, so callers must re-check.
    proc = _call_with_responses("rgw_delete_user 'p$p' true", (curl_exit,))
    assert proc.stdout.strip() == f"RC={rc}", proc.stderr


# ---------------------------------------------------------------------------
# rgw_find_orphaned_users: bulk anti-join vs per-project fallback parity
# ---------------------------------------------------------------------------

PARITY_USERS = [
    "live$live", "gone$gone", "Gone-2$Gone-2", "a$b", "dup$dup$dup", "$",
    "x$", "$x", "bad_char$bad_char", "nodollar", "", "gone$gone",
    "caf\u00e9$caf\u00e9", "live-2$live-2",
]
PARITY_PROJECTS = ["live", "live-2", "unrelated"]


def _find_orphans(tmp_path: Path, bulk: bool) -> subprocess.CompletedProcess[str]:
    users = tmp_path / "users.txt"
    users.write_text("\n".join(PARITY_USERS) + "\n", encoding="utf-8")
    projects = tmp_path / "projects.txt"
    projects.write_text("\n".join(PARITY_PROJECTS) + "\n", encoding="utf-8")
    prefetch = (
        f'_RGW_KEYSTONE_PROJECTS_FILE=$(mktemp); cp "{projects}" "$_RGW_KEYSTONE_PROJECTS_FILE"'
        if bulk else "return 1"
    )
    return run_bash(
        f"""
        set -euo pipefail
        source "{HELPERS}"
        rgw_list_implicit_users() {{ cat "{users}"; }}
        rgw_prefetch_keystone_projects() {{ {prefetch}; }}
        rgw_check_keystone_projects() {{
            local id
            while IFS= read -r id; do
                if grep -Fxq "$id" "{projects}"; then echo "$id exists"; else echo "$id gone"; fi
            done
        }}
        rgw_find_orphaned_users
        echo "ERRORS=$RGW_LAST_FIND_ERRORS"
        """,
        env={"LC_ALL": "en_US.UTF-8"},
    )


def test_bulk_anti_join_matches_per_project_fallback(tmp_path):
    bulk = _find_orphans(tmp_path, bulk=True)
    fallback = _find_orphans(tmp_path, bulk=False)
    assert bulk.returncode == 0, bulk.stderr
    assert fallback.returncode == 0, fallback.stderr
    assert bulk.stdout == fallback.stdout
    assert bulk.stdout.splitlines() == [
        "gone$gone", "Gone-2$Gone-2", "gone$gone", "ERRORS=0",
    ]


@pytest.mark.parametrize("listing", [
    pytest.param("echo a; return 3", id="truncated"),  # keystone_projects.py's exit code
    pytest.param(":", id="empty"),
])
def test_unusable_bulk_listing_falls_back_to_per_project_lookups(listing: str) -> None:
    """A partial or empty bulk view must never feed the anti-join: the live
    projects missing from it would look gone."""
    proc = run_bash(
        f"""
        set -euo pipefail
        source "{HELPERS}"
        rgw_list_implicit_users() {{ printf '%s\\n' 'a$a' 'b$b'; }}
        rgw_list_keystone_project_ids() {{ {listing}; }}
        rgw_check_keystone_projects() {{ sed 's/$/ exists/'; }}
        rgw_find_orphaned_users
        echo "ERRORS=$RGW_LAST_FIND_ERRORS"
        """
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.split() == ["ERRORS=0"]


# ---------------------------------------------------------------------------
# rgw_list_user_bucket_names: the stats-free inventory
# ---------------------------------------------------------------------------

def _names(status: str, body: str) -> subprocess.CompletedProcess[str]:
    return run_bash(
        f"""
        set -euo pipefail
        source "{HELPERS}"
        rgw_curl() {{
            local body_var="$1" status_var="$2"
            shift 2
            echo "CURL $*" >&2
            printf -v "${{body_var}}" '%s' '{body}'
            printf -v "${{status_var}}" '%s' '{status}'
        }}
        rgw_list_user_bucket_names 'p$p' && echo RC=0 || echo RC=$?
        """
    )


def test_bucket_names_listing_is_stats_free():
    proc = _names("200", '["b1","b2"]')
    assert proc.stdout.split() == ["b1", "b2", "RC=0"]
    assert "stats" not in proc.stderr
    assert "CURL GET /bucket uid=p$p format=json" in proc.stderr


def test_bucket_names_listing_accepts_object_entries_and_404():
    assert _names("200", '[{"bucket":"b1"}]').stdout.split() == ["b1", "RC=0"]
    assert "RC=2" in _names("404", "").stdout


def test_bucket_names_listing_rejects_unexpected_bodies():
    assert "RC=1" in _names("200", '{"buckets":[]}').stdout
    assert "RC=1" in _names("200", '[{"other":1}]').stdout
    assert "RC=1" in _names("500", "[]").stdout


def test_fallback_checker_failure_is_inconclusive_not_orphaned():
    """An "error" answer, or an ID left unanswered by a checker that dies, is
    counted as an error, never emitted as an orphan."""
    proc = run_bash(
        f"""
        set -euo pipefail
        source "{HELPERS}"
        rgw_list_implicit_users() {{ printf '%s\\n' 'a$a' 'b$b' 'c$c'; }}
        rgw_prefetch_keystone_projects() {{ return 1; }}
        rgw_check_keystone_projects() {{ cat >/dev/null; printf '%s\\n' 'a gone' 'b error'; return 1; }}
        rgw_find_orphaned_users
        echo "ERRORS=$RGW_LAST_FIND_ERRORS"
        """
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.split() == ["a$a", "ERRORS=2"]


def test_fallback_checks_each_project_once_over_one_checker_call():
    proc = run_bash(
        f"""
        set -euo pipefail
        source "{HELPERS}"
        rgw_list_implicit_users() {{ printf '%s\\n' 'a$a' 'b$b' 'a$a'; }}
        rgw_prefetch_keystone_projects() {{ return 1; }}
        rgw_check_keystone_projects() {{
            echo "CALL" >&2
            local id; while IFS= read -r id; do echo "IN $id" >&2; echo "$id gone"; done
        }}
        rgw_find_orphaned_users
        """
    )
    assert proc.stderr.count("CALL") == 1
    assert proc.stderr.count("IN a") == 1
    assert proc.stdout.split() == ["a$a", "b$b", "a$a"]


def test_implicit_user_listing_rejects_newline_suffixed_uid():
    """jq's `$` matches before a trailing newline; a uid "a$a\\n" printed raw
    would become the line "a$a" and target a different user."""
    proc = run_bash(
        f"""
        set -euo pipefail
        source "{HELPERS}"
        rgw_curl() {{
            local body_var="$1" status_var="$2"
            printf -v "${{body_var}}" '%s' '{{"keys":["a$a\\n","b$b"],"truncated":false}}'
            printf -v "${{status_var}}" '%s' '200'
        }}
        rgw_list_implicit_users
        """,
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout == "b$b\n"


def test_rgw_curl_keeps_credentials_out_of_argv(tmp_path):
    """argv is world-readable via /proc/<pid>/cmdline, so the RGW key pair
    must reach curl only through its -K config, never `--user KEY:SECRET`."""
    bin_dir = tmp_path / "bin"
    argv_file = tmp_path / "argv.txt"
    config_file = tmp_path / "config.txt"
    write_curl_config_shim(bin_dir, argv_file, config_file, "printf 200\n")
    proc = run_bash(
        f"""
        set -euo pipefail
        source "{HELPERS}"
        rgw_curl body code GET "/user" "format=json"
        echo "code=$code"
        """,
        env={
            "PATH": f"{bin_dir}:{BASE_PATH}",
            "RGW_ADMIN_URL": "https://rgw.example.com/admin",
            "RGW_ACCESS_KEY": "AKEY",
            "RGW_SECRET_KEY": 'SECRET"KEY',
        },
    )
    assert proc.returncode == 0, proc.stderr
    assert "code=200" in proc.stdout
    argv = argv_file.read_text()
    assert "SECRET" not in argv and "AKEY" not in argv
    assert "--aws-sigv4" in argv
    assert config_file.read_text() == 'user = "AKEY:SECRET\\"KEY"\n'
    assert "SECRET" not in proc.stderr
