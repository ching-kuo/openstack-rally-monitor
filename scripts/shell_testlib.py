"""Shared helpers for the shell-script test suites in scripts/.

Test-only (excluded from the image by .dockerignore)."""
from __future__ import annotations

import atexit
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

# macOS ships bash 3.2 at /bin/bash; the scripts need bash >= 4 (mapfile), so
# use the first bash on PATH.
_REAL_BASH = shutil.which("bash") or "/bin/bash"

# A directory holding only `bash`, a wrapper around _REAL_BASH, so a nested
# `bash` or a `#!/usr/bin/env bash` shebang resolves to the same bash >= 4,
# never to /bin/bash 3.2, without putting anything else from its directory
# (e.g. all of Homebrew) ahead of the system directories. Removed at exit.
#
# The wrapper defaults LANG to C (what an unset LANG means anyway): with no
# LANG/LC_*, the libintl in Homebrew's bash calls CoreFoundation, which
# intermittently segfaults (exit 139) in a forked subshell. Most tests pass a
# minimal env without LANG.
_BASH_DIR = tempfile.mkdtemp(prefix="shell-testlib-bash-")
BASH = os.path.join(_BASH_DIR, "bash")
with open(BASH, "w") as wrapper:
    wrapper.write(f'#!/bin/sh\n: "${{LANG:=C}}"\nexport LANG\nexec "{_REAL_BASH}" "$@"\n')
os.chmod(BASH, 0o755)
atexit.register(shutil.rmtree, _BASH_DIR, ignore_errors=True)

# A minimal PATH for script runs that still finds jq/flock on Linux and macOS
# (Homebrew last). Tests prepend their shim directory to it.
BASE_PATH = ":".join([_BASH_DIR, "/usr/local/bin", "/usr/bin", "/bin", "/opt/homebrew/bin"])


def write_shim(bin_dir: Path, name: str, body: str) -> None:
    """Write an executable bash shim bin_dir/name running body."""
    bin_dir.mkdir(parents=True, exist_ok=True)
    path = bin_dir / name
    path.write_text("#!/usr/bin/env bash\n" + body)
    path.chmod(0o755)


def write_curl_config_shim(bin_dir: Path, argv_file: Path, config_file: Path,
                           tail: str) -> None:
    """Write a fake curl that records its argv to argv_file and copies the
    `-K <file>` config (how the scripts pass secrets, never via argv) to
    config_file, then runs the shell snippet tail (e.g. "exit 0\\n")."""
    write_shim(
        bin_dir, "curl",
        f'printf "%s\\n" "$*" > "{argv_file}"\n'
        'prev=""\n'
        'for a in "$@"; do\n'
        f'  if [ "$prev" = "-K" ]; then cat "$a" > "{config_file}"; fi\n'
        '  prev="$a"\n'
        "done\n" + tail,
    )


RUN_TESTS = Path(__file__).resolve().parent / "run_tests.sh"
TIMESTAMP = "20260612T120000Z"


def run_harness(tmp_path: Path, command: str, extra_env: dict | None = None,
                bin_dir: Path | None = None, timeout: float = 60) -> subprocess.CompletedProcess:
    """Source run_tests.sh (its main guard makes that side-effect-free) with
    RESULTS_DIR=tmp_path and the run pinned to TIMESTAMP, then run command."""
    run_dir = tmp_path / TIMESTAMP
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "run.log").touch()
    # RUN_DIR and RUN_LOG derive from a fresh TIMESTAMP at source time, so pin
    # them after sourcing.
    overrides = f'TIMESTAMP="{TIMESTAMP}"; RUN_DIR="{run_dir}"; RUN_LOG="{run_dir / "run.log"}"; '
    path = f"{bin_dir}:{BASE_PATH}" if bin_dir else BASE_PATH
    env = {"PATH": path, "RESULTS_DIR": str(tmp_path), **(extra_env or {})}
    return subprocess.run(
        [BASH, "-c", f'source "{RUN_TESTS}" && {overrides} {command}'],
        env=env, capture_output=True, text=True, errors="replace", check=False, timeout=timeout,
    )


def fake_rally(tmp_path: Path, start_body: str) -> tuple[Path, dict[str, str]]:
    """Shim `rally` (calls logged to rally_calls.log; `task start` runs
    start_body) and create a nova scenario. Returns (bin_dir, env)."""
    bin_dir = tmp_path / "bin"
    write_shim(bin_dir, "rally", f"""
echo "$*" >> "{tmp_path / 'rally_calls.log'}"
case "$1 $2" in
  "task start") {start_body} ;;
  "task list") exit 0 ;;
  "task results") echo '[]' ;;
  "task status") echo "Task $3: finished" ;;
esac
""")
    config = tmp_path / "config"
    (config / "scenarios").mkdir(parents=True)
    (config / "scenarios" / "nova.yaml").write_text("---\n")
    return bin_dir, {"RALLY_CONFIG_DIR": str(config)}
