"""Contract tests for numeric configuration used by scripts/entrypoint.sh."""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

import pytest

from shell_testlib import BASE_PATH, BASH, write_shim

SCRIPTS = Path(__file__).resolve().parent
CONFIG = SCRIPTS / "entrypoint_config.sh"
ENTRYPOINT = SCRIPTS / "entrypoint.sh"


def run_snippet(snippet: str, env: dict[str, str], *args: str) -> subprocess.CompletedProcess[str]:
    """Run snippet with entrypoint_config.sh sourced; args are $2, $3, ..."""
    return subprocess.run(
        [BASH, "-c", f'source "$1"; {snippet}', "entrypoint-config-test", str(CONFIG), *args],
        capture_output=True,
        text=True,
        env={"PATH": BASE_PATH, **env},
        check=False,
    )


def run_function(function: str, value: str) -> subprocess.CompletedProcess[str]:
    return run_snippet(f'{function} "$2"', {}, value)


@pytest.mark.parametrize(
    ("minutes", "expression"),
    [
        ("1", "*/1 * * * *"),
        ("15", "*/15 * * * *"),
        ("60", "0 */1 * * *"),
        ("120", "0 */2 * * *"),
        ("1440", "0 0 * * *"),
        ("0060", "0 */1 * * *"),
    ],
)
def test_make_cron_schedule_returns_one_expression(minutes: str, expression: str) -> None:
    result = run_function("make_cron_schedule", minutes)

    assert result.returncode == 0
    assert result.stdout == f"{expression}\n"
    assert result.stderr == ""


@pytest.mark.parametrize(
    ("minutes", "seconds"),
    [("1", "60"), ("15", "900"), ("60", "3600"), ("61", "7200"), ("90", "7200"),
     ("1439", "86400"), ("1440", "86400")],
)
def test_cron_spacing_seconds_is_the_longest_cron_gap(minutes: str, seconds: str) -> None:
    """Same values as exporter metrics_common.cron_spacing_seconds: below an
    hour the step itself, from an hour up the rounded-up whole hours."""
    result = run_function("cron_spacing_seconds", minutes)

    assert result.returncode == 0
    assert result.stdout == f"{seconds}\n"
    assert result.stderr == ""


@pytest.mark.parametrize(("minutes", "expression", "rounded"), [
    ("61", "0 */2 * * *", "120m"),
    ("1439", "0 0 * * *", "1440m"),  # rounds to a day: the daily expression
])
def test_non_hour_interval_warns_on_stderr_without_corrupting_expression(
    minutes: str, expression: str, rounded: str,
) -> None:
    result = run_function("make_cron_schedule", minutes)

    assert result.returncode == 0
    assert result.stdout == f"{expression}\n"
    assert f"Rounding up to {rounded}" in result.stderr


@pytest.mark.parametrize(
    "value",
    ["", "0", "1441", "-1", "+1", "1.5", "15m", " 15 ", "9" * 100],
)
def test_make_cron_schedule_rejects_invalid_values(value: str) -> None:
    result = run_function("make_cron_schedule", value)

    assert result.returncode != 0
    assert result.stdout == ""
    assert "must be a decimal integer from 1 through 1440" in result.stderr


def test_make_cron_schedule_rejects_shell_like_arithmetic_input(tmp_path: Path) -> None:
    marker = tmp_path / "executed"
    value = f'1+arr[$(touch "{marker}")]'

    result = run_function("make_cron_schedule", value)

    assert result.returncode != 0
    assert not marker.exists()


@pytest.mark.parametrize(("function", "raw", "normalized"), [
    ("normalize_port", "1", "1"),
    ("normalize_port", "8080", "8080"),
    ("normalize_port", "65535", "65535"),
    ("normalize_port", "00080", "80"),
    ("normalize_timeout", "1", "1"),
    ("normalize_timeout", "300", "300"),
    ("normalize_timeout", "3600", "3600"),
    ("normalize_timeout", "0090", "90"),
    ("normalize_days", "7", "7"),
    ("normalize_days", "030", "30"),
    ("normalize_days", "36500", "36500"),
    # 0 is a real retention setting: prune every run directory older than a day.
    ("normalize_retention_days", "0", "0"),
])
def test_normalizers_accept_and_normalize_decimal(function: str, raw: str, normalized: str) -> None:
    result = run_function(function, raw)

    assert result.returncode == 0
    assert result.stdout == f"{normalized}\n"
    assert result.stderr == ""


@pytest.mark.parametrize(("function", "values", "error"), [
    ("normalize_port", ["", "0", "65536", "-1", "80/tcp", "8080; id"],
     "must be a decimal integer from 1 through 65535"),
    ("normalize_timeout", ["", "0", "3601", "-1", "5m"],
     "must be a decimal integer from 1 through 3600"),
    ("normalize_days", ["", "-1", "30d", "1e3"], "must be a decimal number of days"),
])
def test_normalizers_reject_invalid_values(function: str, values: list[str], error: str) -> None:
    for value in values:
        result = run_function(function, value)

        assert result.returncode != 0, value
        assert result.stdout == "", value
        assert error in result.stderr, value


def test_or_default_falls_back_with_a_warning() -> None:
    result = run_snippet('or_default normalize_days "30d" 30 UPTIME_WINDOW_DAYS', {})
    assert result.returncode == 0
    assert result.stdout == "30\n"
    assert "UPTIME_WINDOW_DAYS" in result.stderr and "using 30" in result.stderr


def test_or_default_passes_valid_values_through() -> None:
    result = run_snippet('or_default normalize_days "014" 30 UPTIME_WINDOW_DAYS', {})
    assert result.returncode == 0
    assert result.stdout == "14\n"
    assert result.stderr == ""


CREDS = {
    "OS_AUTH_URL": "https://keystone.example.net:5000/v3",
    "OS_USERNAME": "monitor",
    "OS_PASSWORD": "s3cret-value",
    "OS_PROJECT_NAME": "monitoring",
}


def test_check_os_credentials_accepts_complete_set() -> None:
    result = run_snippet("check_os_credentials", CREDS)
    assert result.returncode == 0
    assert result.stderr == ""


def test_check_os_credentials_names_every_missing_variable() -> None:
    env = {**CREDS, "OS_PASSWORD": "", "OS_PROJECT_NAME": ""}
    result = run_snippet("check_os_credentials", env)
    assert result.returncode != 0
    assert "OS_PASSWORD" in result.stderr and "OS_PROJECT_NAME" in result.stderr
    assert "OS_USERNAME" not in result.stderr


def test_check_os_credentials_warns_on_env_sample_placeholders_without_leaking() -> None:
    env = {
        **CREDS,
        "OS_AUTH_URL": "https://your-openstack-api:5000/v3",
        "OS_PASSWORD": "changeme",
    }
    result = run_snippet("check_os_credentials", env)
    assert result.returncode == 0
    assert "WARNING" in result.stderr
    assert "OS_AUTH_URL" in result.stderr and "OS_PASSWORD" in result.stderr
    assert "changeme" not in result.stderr


# The external commands entrypoint.sh uses to change the filesystem or start a
# process. Each is shimmed to record "<name> <args>" and do nothing, so a call
# to one of them that ever moves ahead of `su` is recorded instead of acting.
# su fails, so the script stops at its first side effect. The shims cannot see
# shell redirections (`> /rally/rally_env.tmp`, `> /etc/cron.d/...`); the static
# check below pins those after the first su instead.
SIDE_EFFECT_COMMANDS = ("ln", "mkdir", "chmod", "chown", "touch", "rm", "mv", "cp",
                        "install", "cron", "crontab", "gunicorn", "python3", "tail",
                        "logrotate", "id", "stat")
FIRST_SIDE_EFFECT = "su -s /bin/bash rally -c rally db recreate"


def run_entrypoint(tmp_path: Path, **overrides: str) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    """Run entrypoint.sh with every side-effecting command shimmed. Returns
    the process and the recorded calls, in order."""
    bin_dir = tmp_path / "bin"
    calls = tmp_path / "calls.log"
    record = f'echo "${{0##*/}} $*" >> "{calls}"\n'
    for name in SIDE_EFFECT_COMMANDS:
        write_shim(bin_dir, name, record + "exit 0\n")
    write_shim(bin_dir, "su", record + "exit 1\n")
    env = {
        "PATH": f"{bin_dir}:{BASE_PATH}",
        "RESULTS_DIR": str(tmp_path),
        "OS_AUTH_URL": "https://keystone.example:5000/v3",
        "OS_USERNAME": "monitor",
        "OS_PASSWORD": "pw",
        "OS_PROJECT_NAME": "monitoring",
        **overrides,
    }
    result = subprocess.run([BASH, str(ENTRYPOINT)], env=env,
                            capture_output=True, text=True, check=False)
    return result, calls.read_text().splitlines() if calls.exists() else []


def test_entrypoint_reaches_initialization_with_valid_config(tmp_path: Path) -> None:
    """Positive control for the cases below: valid settings reach the first
    side effect, and nothing else ran before it."""
    result, calls = run_entrypoint(tmp_path)
    assert calls == [FIRST_SIDE_EFFECT], result.stderr


def test_entrypoint_redirect_writes_come_after_first_su() -> None:
    """Redirections to absolute paths (rally_env, the cron file) are writes
    the command shims cannot record; they must stay after the first `su`
    (i.e. after validation, which the run tests above pin before that su)."""
    lines = ENTRYPOINT.read_text().splitlines()
    first_su = next(i for i, line in enumerate(lines) if line.startswith("su "))
    redirects = [i for i, line in enumerate(lines)
                 if not line.lstrip().startswith("#")
                 and re.search(r">\s*/(?!dev/)", line)]
    assert redirects, "expected the rally_env and /etc/cron.d writes"
    assert any("rally_env" in lines[i] for i in redirects)
    assert any("/etc/cron.d" in lines[i] for i in redirects)
    assert min(redirects) > first_su


@pytest.mark.parametrize(("name", "value"), [
    ("RALLY_SCHEDULE_INTERVAL", "4h"),
    ("HEALTH_CHECK_INTERVAL", "0"),
    ("HEALTH_CHECK_TIMEOUT", "3601"),
    ("EXPORTER_PORT", "70000"),
    ("DASHBOARD_PORT", "8080; id"),
    ("OS_PASSWORD", ""),
])
def test_entrypoint_rejects_bad_config_before_any_side_effect(
    tmp_path: Path, name: str, value: str,
) -> None:
    result, calls = run_entrypoint(tmp_path, **{name: value})
    assert result.returncode != 0
    assert calls == []  # no shimmed command ran, su included
    assert name in result.stderr


@pytest.mark.parametrize(("name", "value"), [
    ("UPTIME_WINDOW_DAYS", "30d"),
    ("RALLY_RESULTS_RETENTION_DAYS", "x"),
    ("PROVENANCE_RETENTION_DAYS", "0"),
])
def test_entrypoint_day_counts_warn_and_continue(tmp_path: Path, name: str, value: str) -> None:
    """A day count is never fatal (it must not crash-loop the container):
    warn, then initialize."""
    result, calls = run_entrypoint(tmp_path, **{name: value})
    assert calls == [FIRST_SIDE_EFFECT]
    assert "WARNING" in result.stderr and name in result.stderr


def test_provenance_zero_is_clamped_to_one_day_with_a_warning() -> None:
    """0 would erase the RGW auto-purge authorization ledger on every run, so
    it is raised to 1 with a warning that says why, never refused."""
    result = run_function("normalize_provenance_days", "0")
    assert result.returncode == 0
    assert result.stdout == "1\n"
    assert "PROVENANCE_RETENTION_DAYS=0 would erase the RGW provenance ledger" in result.stderr


@pytest.mark.parametrize(
    ("fn", "raw", "expected"),
    [
        # 0 would be an empty window (null uptime); keep running, loudly.
        ("normalize_days", "0", "1\n"),
        # Huge values are clamped instead of crash-looping.
        ("normalize_days", "99999", "36500\n"),
        ("normalize_days", "123456789012345678901234567890", "36500\n"),
        ("normalize_retention_days", "99999", "36500\n"),
        ("normalize_provenance_days", "99999", "36500\n"),
    ],
)
def test_out_of_range_day_counts_are_clamped_with_a_warning(fn: str, raw: str, expected: str) -> None:
    result = run_function(fn, raw)
    assert result.returncode == 0
    assert result.stdout == expected
    assert "WARNING" in result.stderr


def test_scheduled_jobs_append_their_output_to_the_job_log(tmp_path: Path) -> None:
    """Run the job commands of the cron table and of the initial run, with
    /scripts and /rally moved under tmp_path: stdout and stderr are appended to
    the log the container tails, and cron sees the job's exit status."""
    commands = re.findall(r'(?:^\$\{\w+\} rally |rally -c "(?=/scripts/run_tests))([^"\n]+)',
                          ENTRYPOINT.read_text(), re.M)
    (tmp_path / "rally" / "logs").mkdir(parents=True)
    (tmp_path / "rally" / "rally_env").write_text("JOB_VAR=from-rally-env\n")
    logs = {"run_tests.sh": "rally-tests.log", "health_check.sh": "health-check.log"}
    for script in logs:
        write_shim(tmp_path / "scripts", script,
                   'echo "${0##*/} ${JOB_VAR:-unset}"; echo problem >&2; exit 7\n')

    jobs = []
    for command in commands:
        script = re.search(r"/scripts/(\w+\.sh)", command).group(1)
        log = tmp_path / "rally" / "logs" / logs[script]
        log.write_text("earlier line\n")
        result = subprocess.run(
            [BASH, "-c", re.sub(r"/(scripts|rally)/", rf"{tmp_path}/\1/", command)],
            capture_output=True, text=True, env={"PATH": BASE_PATH}, check=False,
        )
        assert (result.returncode, result.stdout, result.stderr) == (7, "", ""), command
        first, job, *rest = log.read_text().splitlines()
        assert (first, rest) == ("earlier line", ["problem"]), command
        jobs.append(job)
    assert jobs == ["run_tests.sh from-rally-env", "health_check.sh from-rally-env",
                    "run_tests.sh unset"]


def test_entrypoint_dashboard_links_never_dereference_their_destination() -> None:
    """Root creates the /dashboard links. Plain `ln -sf` follows a destination
    that is already a symlink to a directory and creates the new link INSIDE
    it, i.e. root writing into the rally-writable /results. `-T` (GNU; the
    image is Debian) treats the destination as a plain name, `-n` never
    dereferences it."""
    links = [
        line.strip()
        for line in ENTRYPOINT.read_text().splitlines()
        if line.strip().startswith("ln ")
    ]
    assert len(links) == 3  # the JSON files (one loop), runs, themes/custom
    loop = re.search(r"^for name in (.*?); do$", ENTRYPOINT.read_text(), re.M | re.S)
    assert set(loop.group(1).replace("\\\n", " ").split()) == {
        "results.json", "history.json", "dashboard_config.json", "health.json",
        "health_history.json", "announcement-state.json", "run_state.json",
    }
    for line in links:
        flags = line.split()[1]
        assert flags.startswith("-") and {"s", "n", "T"} <= set(flags[1:]), line
