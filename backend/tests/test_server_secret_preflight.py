"""Run the deployment credential checks through the real launcher process."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path


def test_server_secret_preflight_uses_isolated_deployment():
    repo = Path(__file__).resolve().parents[2]
    git_bash = Path("C:/Program Files/Git/bin/bash.exe")
    bash = str(git_bash) if os.name == "nt" and git_bash.is_file() else shutil.which("bash")
    assert bash is not None, "Bash is required for the offline deployment gate"
    env = os.environ.copy()
    env.pop("BASH_ENV", None)
    result = subprocess.run(
        [bash, str(repo / "scripts/tests/test_server_compose.sh")],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=180,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "Production launcher checks passed." in result.stdout
