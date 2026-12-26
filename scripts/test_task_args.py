"""Contract tests for run_tests.sh Rally task argument generation. That main
uses write_task_args (and aborts when it fails) is tested in test_run_main.py."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

from shell_testlib import BASE_PATH, BASH, write_shim

SCRIPT = Path(__file__).resolve().parent / "run_tests.sh"


def write_task_args(
    target: Path, env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            BASH,
            "-c",
            'source "$1"; write_task_args "$2"',
            "task-args-test",
            str(SCRIPT),
            str(target),
        ],
        env={"PATH": BASE_PATH, "RESULTS_DIR": str(target.parent), **(env or {})},
        capture_output=True,
        text=True,
        check=False,
    )


def test_defaults_match_existing_task_argument_contract(tmp_path: Path) -> None:
    target = tmp_path / "task_args.json"

    result = write_task_args(target)

    assert result.returncode == 0, result.stderr
    assert json.loads(target.read_text()) == {
        "env": {
            "RALLY_NOVA_FLAVOR": "m1.tiny",
            "RALLY_NOVA_IMAGE": "cirros-0.6.2-x86_64-disk",
            "OS_AUTH_URL": "",
        }
    }


def test_special_text_round_trips_as_json_data(tmp_path: Path) -> None:
    target = tmp_path / "task_args.json"
    env = {
        "RALLY_NOVA_FLAVOR": 'tiny "quoted" \\ flavor\nsecond line',
        "RALLY_NOVA_IMAGE": "cirros-雪-\timage",
        "OS_AUTH_URL": 'https://identity.example/v3/path?note="quoted"&next=\\value',
    }

    result = write_task_args(target, env)

    assert result.returncode == 0, result.stderr
    assert json.loads(target.read_text()) == {"env": env}


def test_generation_failure_preserves_existing_target(tmp_path: Path) -> None:
    target = tmp_path / "task_args.json"
    target.write_text('{"existing": true}\n')
    failing_bin = tmp_path / "failing-bin"
    write_shim(failing_bin, "jq", "exit 42\n")

    result = write_task_args(target, {"PATH": f"{failing_bin}:{BASE_PATH}"})

    assert result.returncode != 0
    assert target.read_text() == '{"existing": true}\n'
    assert not target.with_suffix(".json.tmp").exists()
