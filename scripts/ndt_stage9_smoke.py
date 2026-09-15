"""Run the built NDT UI against a disposable real Gateway (no algorithm/model fixture)."""

from __future__ import annotations

import argparse
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

from ndt_baseline import ROOT, isolated_environment


def free_port() -> int:
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return listener.getsockname()[1]


def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--label", choices=("stage9", "stage10", "stage11"), default="stage9")
    args = parser.parse_args()
    logs = ROOT / f".tools/ndt-stage0/{args.label}-real-ui"
    logs.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="ndt-stage9-") as temporary:
        env = isolated_environment(Path(temporary))
        if os.environ.get("PLAYWRIGHT_CHANNEL"):
            env["PLAYWRIGHT_CHANNEL"] = os.environ["PLAYWRIGHT_CHANNEL"]
        gateway_port, ui_port = free_port(), free_port()
        env.update({"GATEWAY_ENABLE_LOCAL_AUTH": "true", "AGENT_BASE_STRICT_USER_CONTEXT": "true", "NDT_TEST_GATEWAY": f"http://127.0.0.1:{gateway_port}", "NDT_UI_BASE_URL": f"http://127.0.0.1:{ui_port}", "NO_PROXY": "127.0.0.1,localhost"})
        commands = [
            ([sys.executable, "-m", "uvicorn", "app.gateway.app:app", "--host", "127.0.0.1", "--port", str(gateway_port)], ROOT / "backend", "gateway"),
            ([shutil.which("node"), str(ROOT / "frontend/node_modules/next/dist/bin/next"), "start", "--hostname", "127.0.0.1", "--port", str(ui_port)], ROOT / "frontend", "frontend"),
        ]
        processes, outputs = [], []
        try:
            for command, cwd, label in commands:
                output = (logs / f"{label}.log").open("w", encoding="utf-8")
                outputs.append(output)
                processes.append(subprocess.Popen(command, cwd=cwd, env=env, stdout=output, stderr=subprocess.STDOUT, creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0))
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            for url in (env["NDT_TEST_GATEWAY"] + "/health", env["NDT_UI_BASE_URL"] + "/login"):
                deadline = time.monotonic() + 60
                while True:
                    try:
                        with opener.open(url, timeout=3) as response:
                            if response.status == 200:
                                break
                    except (urllib.error.URLError, TimeoutError):
                        if time.monotonic() >= deadline:
                            raise RuntimeError(f"Server not ready: {url}; see {logs}") from None
                        time.sleep(0.3)
            with (logs / "playwright.log").open("w", encoding="utf-8") as output:
                result = subprocess.run(
                    [shutil.which("node"), str(ROOT / "frontend/node_modules/@playwright/test/cli.js"), "test", "--config=playwright.ndt.config.ts"], cwd=ROOT / "frontend", env=env, stdout=output, stderr=subprocess.STDOUT, timeout=180
                )
            print((logs / "playwright.log").read_text(encoding="utf-8"))
            return result.returncode
        finally:
            for process in processes:
                process.terminate()
            for process in processes:
                try:
                    process.wait(timeout=20)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=10)
            for output in outputs:
                output.close()


if __name__ == "__main__":
    raise SystemExit(main())
