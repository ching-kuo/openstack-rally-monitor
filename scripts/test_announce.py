"""Regression tests for scripts/announce.sh — the operator announcement CLI.

The CLI manages /results/announcement-state.json with five subcommands:
post | update | clear | list | auto-clear-if-all-green.

Tests drive the script via subprocess with RESULTS_DIR pointed at a tmp_path.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from shell_testlib import BASE_PATH, BASH, write_shim

SCRIPT = Path(__file__).resolve().parent / "announce.sh"
RUN_STATUS_CASES = json.loads(
    (Path(__file__).resolve().parents[1] / "testdata" / "run_status_cases.json").read_text()
)["cases"]


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def run_cli(
    tmp_path: Path,
    *argv: str,
    expect_success: bool = False,
) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["RESULTS_DIR"] = str(tmp_path)
    result = subprocess.run(
        [BASH, str(SCRIPT), *argv],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    if expect_success and result.returncode != 0:
        raise AssertionError(
            f"CLI exited {result.returncode}\nstdout:\n{result.stdout}\nstderr:\n{result.stderr}"
        )
    return result


def read_state(tmp_path: Path) -> dict:
    path = tmp_path / "announcement-state.json"
    return json.loads(path.read_text())


def write_state(tmp_path: Path, state: dict) -> None:
    (tmp_path / "announcement-state.json").write_text(json.dumps(state))


def write_summary(tmp_path: Path, summary: dict, name: str = "latest_summary.json") -> Path:
    path = tmp_path / name
    path.write_text(json.dumps(summary))
    return path


# ---------------------------------------------------------------------------
# post: happy paths
# ---------------------------------------------------------------------------

class TestPostHappyPath:
    def test_post_incident_creates_well_formed_record(self, tmp_path: Path) -> None:
        result = run_cli(
            tmp_path, "post", "--type", "incident", "--body", "RGW degraded",
            expect_success=True,
        )
        record_id = result.stdout.strip()
        assert re.match(r"^incident-\d{8}T\d{6}Z-[0-9a-f]{8}$", record_id), record_id

        state = read_state(tmp_path)
        assert list(state.keys()) == ["announcements"]
        assert len(state["announcements"]) == 1
        rec = state["announcements"][0]
        assert rec["id"] == record_id
        assert rec["type"] == "incident"
        assert rec["body"] == "RGW degraded"
        assert rec["expires_at"] is None
        assert rec["effective_from"] is None
        assert rec["updates"] == []
        assert re.match(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$", rec["created_at"])

    def test_post_maintenance_stores_expires_at(self, tmp_path: Path) -> None:
        result = run_cli(
            tmp_path, "post", "--type", "maintenance", "--body", "Lab maintenance",
            "--expires-at", "2026-05-16T18:00:00Z",
            expect_success=True,
        )
        record_id = result.stdout.strip()
        rec = read_state(tmp_path)["announcements"][0]
        assert rec["id"] == record_id
        assert rec["type"] == "maintenance"
        assert rec["expires_at"] == "2026-05-16T18:00:00Z"
        assert rec["effective_from"] is None

    def test_post_scheduled_stores_both_timestamps(self, tmp_path: Path) -> None:
        result = run_cli(
            tmp_path, "post", "--type", "scheduled", "--body", "Upgrade",
            "--effective-from", "2026-05-17T10:00:00Z",
            "--expires-at", "2026-05-17T12:00:00Z",
            expect_success=True,
        )
        rec = read_state(tmp_path)["announcements"][0]
        assert rec["id"] == result.stdout.strip()
        assert rec["type"] == "scheduled"
        assert rec["effective_from"] == "2026-05-17T10:00:00Z"
        assert rec["expires_at"] == "2026-05-17T12:00:00Z"

    def test_post_trims_whitespace_from_body(self, tmp_path: Path) -> None:
        run_cli(
            tmp_path, "post", "--type", "incident", "--body", "   trimmed   ",
            expect_success=True,
        )
        assert read_state(tmp_path)["announcements"][0]["body"] == "trimmed"

    def test_post_500_char_body_accepted(self, tmp_path: Path) -> None:
        body = "x" * 500
        run_cli(
            tmp_path, "post", "--type", "incident", "--body", body,
            expect_success=True,
        )
        assert read_state(tmp_path)["announcements"][0]["body"] == body

    def test_post_body_with_quotes_and_backslashes(self, tmp_path: Path) -> None:
        body = 'has "quotes" and back\\slash'
        run_cli(tmp_path, "post", "--type", "incident", "--body", body, expect_success=True)
        assert read_state(tmp_path)["announcements"][0]["body"] == body


# ---------------------------------------------------------------------------
# post: validation
# ---------------------------------------------------------------------------

class TestPostValidation:
    @pytest.mark.parametrize(("argv", "error"), [
        pytest.param(("--type", "maintenance", "--body", "x"),
                     "maintenance requires --expires-at",
                     id="maintenance-without-expires-at"),
        pytest.param(("--type", "maintenance", "--body", "x",
                      "--expires-at", "2026-05-17T12:00:00Z",
                      "--effective-from", "2026-05-17T10:00:00Z"),
                     "do not accept --effective-from",
                     id="maintenance-with-effective-from"),
        pytest.param(("--type", "scheduled", "--body", "x",
                      "--expires-at", "2026-05-17T12:00:00Z"),
                     "scheduled requires --effective-from",
                     id="scheduled-without-effective-from"),
        pytest.param(("--type", "scheduled", "--body", "x",
                      "--effective-from", "2026-05-17T10:00:00Z"),
                     "scheduled requires --expires-at",
                     id="scheduled-without-expires-at"),
        pytest.param(("--type", "incident", "--body", "x",
                      "--expires-at", "2026-05-17T12:00:00Z"),
                     "do not accept --expires-at", id="incident-with-expires-at"),
        pytest.param(("--type", "incident", "--body", "x",
                      "--effective-from", "2026-05-17T10:00:00Z"),
                     "do not accept --effective-from", id="incident-with-effective-from"),
        pytest.param(("--type", "bogus", "--body", "x"), "invalid --type", id="unknown-type"),
        pytest.param(("--type", "incident", "--body", "x" * 501),
                     "body exceeds 500 characters", id="overlong-body"),
        pytest.param(("--type", "maintenance", "--body", "x",
                      "--expires-at", "2026-13-45T99:99:99Z"),
                     "is not a valid UTC datetime", id="bogus-iso-timestamp"),
        pytest.param(("--type", "maintenance", "--body", "x",
                      "--expires-at", "2026-05-16T18:00:00"),
                     "must be ISO 8601 UTC", id="iso-timestamp-missing-trailing-z"),
        # strptime alone would accept this one.
        pytest.param(("--type", "maintenance", "--body", "x",
                      "--expires-at", "2026-5-16T18:00:00Z"),
                     "must be ISO 8601 UTC", id="iso-timestamp-unpadded"),
        pytest.param(("--type", "incident", "--body", "   "),
                     "body cannot be empty", id="empty-body"),
    ])
    def test_invalid_post_rejected_without_writing_state(
        self, tmp_path: Path, argv: tuple[str, ...], error: str,
    ) -> None:
        result = run_cli(tmp_path, "post", *argv)
        assert result.returncode != 0
        assert error in result.stderr
        assert not (tmp_path / "announcement-state.json").exists()


# ---------------------------------------------------------------------------
# update
# ---------------------------------------------------------------------------

class TestUpdate:
    def test_update_appends_to_incident(self, tmp_path: Path) -> None:
        post_result = run_cli(
            tmp_path, "post", "--type", "incident", "--body", "initial",
            expect_success=True,
        )
        record_id = post_result.stdout.strip()
        run_cli(tmp_path, "update", record_id, "--body", "follow-up", expect_success=True)

        rec = read_state(tmp_path)["announcements"][0]
        assert len(rec["updates"]) == 1
        assert rec["updates"][0]["body"] == "follow-up"
        assert re.match(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$", rec["updates"][0]["ts"])

    def test_update_on_scheduled_rejected(self, tmp_path: Path) -> None:
        post_result = run_cli(
            tmp_path, "post", "--type", "scheduled", "--body", "x",
            "--effective-from", "2026-05-17T10:00:00Z",
            "--expires-at", "2026-05-17T12:00:00Z",
            expect_success=True,
        )
        record_id = post_result.stdout.strip()
        result = run_cli(tmp_path, "update", record_id, "--body", "nope")
        assert result.returncode != 0
        assert "scheduled announcements do not accept updates" in result.stderr
        assert read_state(tmp_path)["announcements"][0]["updates"] == []

    def test_update_missing_id_rejected(self, tmp_path: Path) -> None:
        write_state(tmp_path, {"announcements": []})
        result = run_cli(tmp_path, "update", "no-such-id", "--body", "x")
        assert result.returncode != 0
        assert "no announcement with id no-such-id" in result.stderr
        assert read_state(tmp_path) == {"announcements": []}

    def test_update_trims_whitespace(self, tmp_path: Path) -> None:
        post_result = run_cli(
            tmp_path, "post", "--type", "incident", "--body", "x", expect_success=True,
        )
        record_id = post_result.stdout.strip()
        run_cli(tmp_path, "update", record_id, "--body", "   spaced   ", expect_success=True)
        assert read_state(tmp_path)["announcements"][0]["updates"][0]["body"] == "spaced"

    def test_update_overlong_body_rejected(self, tmp_path: Path) -> None:
        post_result = run_cli(
            tmp_path, "post", "--type", "incident", "--body", "x", expect_success=True,
        )
        record_id = post_result.stdout.strip()
        result = run_cli(tmp_path, "update", record_id, "--body", "x" * 501)
        assert result.returncode != 0
        assert "body exceeds 500 characters" in result.stderr
        assert read_state(tmp_path)["announcements"][0]["updates"] == []


# ---------------------------------------------------------------------------
# clear
# ---------------------------------------------------------------------------

class TestClear:
    def test_clear_removes_record(self, tmp_path: Path) -> None:
        post_result = run_cli(
            tmp_path, "post", "--type", "incident", "--body", "x", expect_success=True,
        )
        record_id = post_result.stdout.strip()
        result = run_cli(tmp_path, "clear", record_id, expect_success=True)
        assert read_state(tmp_path)["announcements"] == []
        assert f"cleared {record_id}" in result.stderr

    def test_clear_missing_id_is_idempotent(self, tmp_path: Path) -> None:
        write_state(tmp_path, {"announcements": []})
        result = run_cli(tmp_path, "clear", "no-such-id")
        assert result.returncode == 0
        # Idempotent, but a typo'd id must not look like a successful clear.
        assert "no announcement with id no-such-id" in result.stderr

    def test_clear_missing_id_when_file_absent_is_idempotent(self, tmp_path: Path) -> None:
        result = run_cli(tmp_path, "clear", "no-such-id")
        assert result.returncode == 0
        assert "no announcement with id no-such-id" in result.stderr
        assert not (tmp_path / "announcement-state.json").exists()


# ---------------------------------------------------------------------------
# list
# ---------------------------------------------------------------------------

class TestList:
    def test_list_on_missing_file_returns_empty(self, tmp_path: Path) -> None:
        result = run_cli(tmp_path, "list", expect_success=True)
        assert json.loads(result.stdout) == {"announcements": []}

    def test_list_returns_all_records(self, tmp_path: Path) -> None:
        run_cli(tmp_path, "post", "--type", "incident", "--body", "one", expect_success=True)
        run_cli(tmp_path, "post", "--type", "incident", "--body", "two", expect_success=True)
        result = run_cli(tmp_path, "list", expect_success=True)
        payload = json.loads(result.stdout)
        assert [rec["body"] for rec in payload["announcements"]] == ["one", "two"]


# ---------------------------------------------------------------------------
# auto-clear-if-all-green
# ---------------------------------------------------------------------------

SERVICES = ("keystone", "nova", "neutron", "glance", "cinder", "swift")


def make_services_dict(status: str = "passed") -> dict:
    """Keyed-object .services shape (matches build_summary in run_tests.sh)."""
    return {
        svc: {
            "status": status,
            "duration": 0,
            "total_iterations": 1,
            "failed_iterations": 0,
            "sla_passed": True,
            "scenarios": [],
        }
        for svc in SERVICES
    }


INCIDENT = {"id": "incident-1", "type": "incident", "body": "x",
            "created_at": "2026-05-16T14:00:00Z", "expires_at": None,
            "effective_from": None, "updates": []}


@pytest.fixture
def incident_state(tmp_path: Path) -> Path:
    """A state file holding one active incident."""
    write_state(tmp_path, {"announcements": [INCIDENT]})
    return tmp_path


class TestAutoClear:
    def test_all_green_clears_incidents_only(self, tmp_path: Path) -> None:
        write_state(tmp_path, {
            "announcements": [
                INCIDENT,
                {"id": "maint-1", "type": "maintenance", "body": "y",
                 "created_at": "2026-05-16T10:00:00Z",
                 "expires_at": "2026-05-16T18:00:00Z",
                 "effective_from": None, "updates": []},
                {"id": "sched-1", "type": "scheduled", "body": "z",
                 "created_at": "2026-05-16T09:00:00Z",
                 "expires_at": "2026-05-17T12:00:00Z",
                 "effective_from": "2026-05-17T10:00:00Z", "updates": []},
            ]
        })
        write_summary(tmp_path, {
            "timestamp": "20260516T140000Z",
            "services": make_services_dict("passed"),
        })
        # No --summary-file: the default is RESULTS_DIR/latest_summary.json.
        run_cli(tmp_path, "auto-clear-if-all-green", expect_success=True)
        state = read_state(tmp_path)
        ids = {rec["id"] for rec in state["announcements"]}
        assert ids == {"maint-1", "sched-1"}

    # A missing or malformed summary file is a no-op.
    @pytest.mark.parametrize("summary", [
        pytest.param(None, id="missing-summary-file"),
        pytest.param("{this is not json", id="malformed-summary-file"),
    ])
    def test_unreadable_summary_leaves_incidents(
        self, incident_state: Path, summary: str | None,
    ) -> None:
        summary_path = incident_state / "summary.json"
        if summary is not None:
            summary_path.write_text(summary)
        result = run_cli(
            incident_state, "auto-clear-if-all-green",
            "--summary-file", str(summary_path),
        )
        assert result.returncode == 0
        assert read_state(incident_state)["announcements"] == [INCIDENT]

    def test_runs_without_announcement_state_file(self, tmp_path: Path) -> None:
        """Auto-clear must not fail when there's no state file yet (idle dashboard)."""
        summary_path = write_summary(tmp_path, {
            "timestamp": "20260516T140000Z",
            "services": make_services_dict("passed"),
        })
        result = run_cli(
            tmp_path, "auto-clear-if-all-green",
            "--summary-file", str(summary_path),
        )
        assert result.returncode == 0
        assert not (tmp_path / "announcement-state.json").exists()

    @pytest.mark.parametrize(
        "case",
        RUN_STATUS_CASES,
        ids=[c["id"] for c in RUN_STATUS_CASES],
    )
    def test_run_status_cases(self, incident_state: Path, case: dict) -> None:
        summary_path = write_summary(incident_state, case["summary"], name="summary.json")
        result = run_cli(
            incident_state, "auto-clear-if-all-green",
            "--summary-file", str(summary_path),
        )
        assert result.returncode == 0
        expected = [] if case["passed"] else [INCIDENT]
        assert read_state(incident_state)["announcements"] == expected


# ---------------------------------------------------------------------------
# Atomicity + ID entropy
# ---------------------------------------------------------------------------

class TestRobustness:
    def test_burst_posts_get_distinct_ids(self, tmp_path: Path) -> None:
        """Posts within the same second still get distinct IDs and records
        (end to end; the generator itself is pinned below)."""
        ids = [
            run_cli(tmp_path, "post", "--type", "incident", "--body", "x",
                    expect_success=True).stdout.strip()
            for _ in range(5)
        ]
        assert len(set(ids)) == 5
        assert [rec["id"] for rec in read_state(tmp_path)["announcements"]] == ids

    # announce.sh runs main when sourced, so generate_id is extracted from it.
    # `date` is stubbed to one second, so only the random suffix differs.
    GENERATE_ID = (
        f'eval "$(sed -n "/^generate_id() {{/,/^}}/p" "{SCRIPT}")"\n'
        "date() { echo 20260612T120000Z; }\n"
    )

    def test_generate_id_asks_for_32_bits_as_8_hex(self, tmp_path: Path) -> None:
        """Deterministic: the generator requests exactly 4 random bytes and
        formats them as exactly 8 lowercase hex characters."""
        calls = tmp_path / "calls.log"
        # Bytes 00 0a ff 01: leading zeros and a newline byte must survive
        # the od|tr formatting as hex digits.
        write_shim(tmp_path / "bin", "head",
                   f'echo "head $*" >> "{calls}"\n' + r"printf '\x00\x0a\xff\x01'" + "\n")
        result = subprocess.run(
            [BASH, "-c", self.GENERATE_ID + "generate_id incident"],
            env={"PATH": f"{tmp_path / 'bin'}:{BASE_PATH}"},
            capture_output=True, text=True, check=True,
        )
        assert result.stdout == "incident-20260612T120000Z-000aff01"
        assert calls.read_text().splitlines() == ["head -c 4 /dev/urandom"]

    @pytest.mark.parametrize("corrupt", ["{this is not json", "{}"])
    def test_corrupt_state_file_does_not_clobber_on_post(
        self, tmp_path: Path, corrupt: str,
    ) -> None:
        """If the state file is corrupt or has the wrong shape, the CLI must not
        silently overwrite it — operator data could be lost."""
        (tmp_path / "announcement-state.json").write_text(corrupt)
        result = run_cli(tmp_path, "post", "--type", "incident", "--body", "x")
        assert result.returncode != 0
        assert "malformed" in result.stderr
        # File contents preserved verbatim
        assert (tmp_path / "announcement-state.json").read_text() == corrupt

    @pytest.mark.skipif(shutil.which("flock") is None,
                        reason="flock unavailable in this environment")
    def test_concurrent_posts_do_not_lose_records(self, tmp_path: Path) -> None:
        """flock must serialize concurrent mutators. Without locking, two
        simultaneous read-modify-write cycles can race and drop one record.
        With the lock, every post must show up in the final state."""
        import concurrent.futures

        # Seed an empty state so all 20 posts share the same starting point.
        write_state(tmp_path, {"announcements": []})

        def post_one(idx: int) -> str:
            result = run_cli(
                tmp_path, "post", "--type", "incident", "--body", f"msg-{idx}",
                expect_success=True,
            )
            return result.stdout.strip()

        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            ids = list(pool.map(post_one, range(20)))

        assert len(set(ids)) == 20
        final = read_state(tmp_path)
        assert len(final["announcements"]) == 20
        stored_ids = {rec["id"] for rec in final["announcements"]}
        assert stored_ids == set(ids)

    def test_jq_failure_leaves_existing_state_intact(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """If jq fails during a post, the previous state file must survive
        untouched and no tmp file may be left behind."""
        run_cli(tmp_path, "post", "--type", "incident", "--body", "first",
                expect_success=True)
        first_state = (tmp_path / "announcement-state.json").read_text()

        bin_dir = tmp_path / "fake-bin"
        write_shim(bin_dir, "jq", "exit 1\n")

        monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")
        result = run_cli(tmp_path, "post", "--type", "incident", "--body", "second")
        assert result.returncode != 0
        # Original state file untouched — neither overwritten nor truncated.
        assert (tmp_path / "announcement-state.json").read_text() == first_state
        assert list(tmp_path.glob("announcement-state.json.tmp*")) == []


# ---------------------------------------------------------------------------
# Usage / help
# ---------------------------------------------------------------------------

class TestUsage:
    def test_no_args_prints_usage(self, tmp_path: Path) -> None:
        result = run_cli(tmp_path)
        assert result.returncode == 64
        assert "Usage:" in result.stderr

    @pytest.mark.parametrize(
        "argv", [("post",), ("update", "some-id"), ("auto-clear-if-all-green",)],
    )
    def test_unknown_flag_is_a_clear_error(self, tmp_path: Path, argv: tuple) -> None:
        result = run_cli(tmp_path, *argv, "--bogus")
        assert result.returncode != 0
        assert f"unknown {argv[0]} flag: --bogus" in result.stderr

    @pytest.mark.parametrize(
        "argv",
        [
            ("post", "--type"),
            ("post", "--type", "incident", "--body"),
            ("post", "--type", "maintenance", "--body", "x", "--expires-at"),
            ("update", "some-id", "--body"),
            ("auto-clear-if-all-green", "--summary-file"),
        ],
    )
    def test_flag_without_value_is_a_clear_error(self, tmp_path: Path, argv: tuple) -> None:
        result = run_cli(tmp_path, *argv)
        assert result.returncode != 0
        assert f"{argv[-1]} requires a value" in result.stderr

    @pytest.mark.parametrize("sub", ["post", "update", "clear", "auto-clear-if-all-green"])
    def test_subcommand_help_prints_usage(self, tmp_path: Path, sub: str) -> None:
        result = run_cli(tmp_path, sub, "--help")
        assert result.returncode == 0
        assert "Usage" in result.stderr
        assert not (tmp_path / "announcement-state.json").exists()

    def test_unknown_subcommand_with_help_is_still_an_error(self, tmp_path: Path) -> None:
        result = run_cli(tmp_path, "frobnicate", "--help")
        assert result.returncode == 64
        assert "unknown subcommand" in result.stderr

    def test_usage_documents_type_rules_and_auto_clear(self, tmp_path: Path) -> None:
        result = run_cli(tmp_path, "--help")
        assert "maintenance requires --expires-at" in result.stderr
        assert "auto-cleared" in result.stderr
        assert "UTC" in result.stderr
