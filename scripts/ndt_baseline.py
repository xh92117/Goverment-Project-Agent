"""Run stage-0 checks with fresh, disposable application state and no credentials."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import shutil
import socket
import subprocess
import secrets
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def isolated_environment(state: Path) -> dict[str, str]:
    """Keep OS/tool discovery variables; do not inherit application secrets or paths."""
    allowed = {
        "PATH",
        "SYSTEMROOT",
        "WINDIR",
        "COMSPEC",
        "PATHEXT",
        "TEMP",
        "TMP",
        "USERPROFILE",
        "HOME",
        "APPDATA",
        "LOCALAPPDATA",
        "PROGRAMFILES",
        "PROGRAMFILES(X86)",
        "PROGRAMDATA",
        "SYSTEMDRIVE",
        "NUMBER_OF_PROCESSORS",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "NO_PROXY",
    }
    env = {key: value for key, value in os.environ.items() if key.upper() in allowed}
    config = state / "config.yaml"
    shutil.copyfile(ROOT / "configs/ndt-baseline.example.yaml", config)
    extensions = state / "extensions_config.json"
    extensions.write_text('{"mcpServers": {}, "skills": {}}\n', encoding="utf-8")
    env.update(
        {
            "PYTHONUTF8": "1",
            "PYTHONIOENCODING": "utf-8",
            "PYTHONUNBUFFERED": "1",
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHON_DOTENV_DISABLED": "1",
            "PYTHONPATH": os.pathsep.join([str(ROOT / "backend"), str(ROOT / "backend/packages/harness")]),
            "UV_PROJECT_ENVIRONMENT": str(ROOT / ".venv"),
            # Application checks use canonical runtime variables.
            "AGENT_BASE_PROJECT_ROOT": str(ROOT),
            "AGENT_BASE_HOME": str(state / "runtime"),
            "NDT_SOFTWARE_RUNTIME_ROOT": str(state / "instrument-sdks"),
            "AGENT_BASE_CONFIG_PATH": str(config),
            "AGENT_BASE_EXTENSIONS_CONFIG_PATH": str(extensions),
            "AGENT_BASE_KNOWLEDGE_ROOT": str(state / "public-knowledge"),
            "GATEWAY_ENABLE_LOCAL_AUTH": "false",
            "ADMIN_BOOTSTRAP_TOKEN": secrets.token_urlsafe(32),
            "LANGSMITH_TRACING": "false",
            "LANGFUSE_TRACING": "false",
            "NEXT_TELEMETRY_DISABLED": "1",
            "NEXT_PUBLIC_ENABLE_LOCAL_AUTH": "true",
        }
    )
    return env


async def gateway_probe(*, ndt_smoke: bool = False) -> None:
    """Exercise real ASGI import, TCP serving, SQLite/auth startup and shutdown."""
    import httpx
    import uvicorn

    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    port = listener.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config("app.gateway.app:app", log_level="info"))
    task = asyncio.create_task(server.serve(sockets=[listener]))
    try:
        async with asyncio.timeout(45):
            while not server.started:
                if task.done():
                    await task
                    raise RuntimeError("Gateway exited before startup")
                await asyncio.sleep(0.1)
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", trust_env=False) as client:
            for path, expected in [("/health", 200), ("/api/v1/auth/setup-status", 200), ("/api/projects", 401), ("/api/ndt/standards", 401)]:
                response = await client.get(path)
                assert response.status_code == expected, (path, response.status_code, response.text)
                print(f"PASS GET {path}: {response.status_code}", flush=True)
            if ndt_smoke:
                from ndt_stage3_smoke import standards_probe

                await standards_probe(client)
        from deerflow.config.database_config import DatabaseConfig

        database = Path(DatabaseConfig(backend="sqlite").sqlite_path)
        assert database.is_file(), database
        print("PASS real SQLite database created in isolated state", flush=True)
    finally:
        server.should_exit = True
        await asyncio.wait_for(task, timeout=20)
        listener.close()
    print("PASS graceful Gateway shutdown (no pytest/conftest mocks)", flush=True)


def frontend_probe() -> None:
    """Serve the actual production build and request its existing auth pages."""
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    command = [shutil.which("node"), str(ROOT / "frontend/node_modules/next/dist/bin/next"), "start", "--hostname", "127.0.0.1", "--port", str(port)]
    server = subprocess.Popen(command, cwd=ROOT / "frontend")
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        deadline = time.monotonic() + 45
        for path in ("/login", "/setup"):
            while True:
                try:
                    with opener.open(f"http://127.0.0.1:{port}{path}", timeout=5) as response:
                        assert response.status == 200
                        assert b"<!DOCTYPE html>" in response.read()
                    print(f"PASS real Next.js GET {path}: 200 HTML", flush=True)
                    break
                except urllib.error.URLError:
                    if server.poll() is not None or time.monotonic() >= deadline:
                        raise
                    time.sleep(0.25)
    finally:
        server.terminate()
        server.wait(timeout=15)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("check", choices=["backend", "frontend", "startup", "ndt-startup", "frontend-startup", "gateway-probe", "frontend-probe"])
    parser.add_argument("--ndt-smoke", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--label", default="baseline")
    parser.add_argument("--tests", nargs="+", default=["tests/"], help="Backend pytest paths; defaults to the complete suite")
    parser.add_argument("--auth", choices=["true", "false"], default="false", help="Backend test mode; startup always enables real auth")
    args = parser.parse_args()
    if args.check == "gateway-probe":
        asyncio.run(gateway_probe(ndt_smoke=args.ndt_smoke))
        return 0
    if args.check == "frontend-probe":
        frontend_probe()
        return 0

    logs = ROOT / ".tools/ndt-stage0" / args.label
    logs.mkdir(parents=True, exist_ok=True)
    python = ROOT / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    uv = shutil.which("uv")
    pnpm = shutil.which("pnpm.cmd" if os.name == "nt" else "pnpm")
    if args.check == "backend":
        locked = [uv, "run", "--frozen", "--all-packages"]
        for extra in ("mcp", "documents", "search", "channels", "acp", "sandbox-kubernetes"):
            locked.extend(["--extra", extra])
        commands = [
            ("pytest", [*locked, "python", "-m", "pytest", *args.tests, "-q", "--tb=short"]),
            ("ruff-check", [*locked, "ruff", "check", "."]),
            ("ruff-format", [*locked, "ruff", "format", "--check", "."]),
        ]
    elif args.check == "frontend":
        commands = [(name, [pnpm, name]) for name in ("lint", "typecheck", "test", "build")]
    elif args.check == "frontend-startup":
        commands = [("frontend-startup", [str(python), str(Path(__file__).resolve()), "frontend-probe"])]
    else:
        commands = [("startup", [str(python), str(Path(__file__).resolve()), "gateway-probe"])]
        if args.check == "ndt-startup":
            commands[0][1].append("--ndt-smoke")

    results = []
    for name, command in commands:
        if not command[0]:
            raise RuntimeError(f"Required executable missing for {name}")
        # Each check gets fresh paths; failed tests cannot contaminate the next check.
        with tempfile.TemporaryDirectory(prefix="ndt-stage0-") as temporary:
            env = isolated_environment(Path(temporary))
            env["GATEWAY_ENABLE_LOCAL_AUTH"] = args.auth
            if args.check in {"startup", "ndt-startup"}:
                env.update({"GATEWAY_ENABLE_LOCAL_AUTH": "true", "AGENT_BASE_STRICT_USER_CONTEXT": "true"})
            cwd = ROOT / ("frontend" if args.check == "frontend" else "backend")
            log = logs / f"{name}.log"
            started = time.monotonic()
            print(f"Running {name}; log: {log}", flush=True)
            with log.open("w", encoding="utf-8") as output:
                output.write(f"cwd: {cwd}\ncommand: {command}\nstate: {temporary}\n")
                output.flush()
                try:
                    completed = subprocess.run(command, cwd=cwd, env=env, stdout=output, stderr=subprocess.STDOUT, timeout=1800 if args.check != "startup" else 90)
                    status = completed.returncode
                except subprocess.TimeoutExpired:
                    output.write("\nTIMEOUT\n")
                    status = 124
            results.append({"check": name, "exit_code": status, "seconds": round(time.monotonic() - started, 2), "log": str(log.relative_to(ROOT))})
            print(json.dumps(results[-1]), flush=True)
    (logs / f"{args.check}-results.json").write_text(json.dumps(results, indent=2) + "\n", encoding="utf-8")
    return int(any(item["exit_code"] for item in results))


if __name__ == "__main__":
    sys.exit(main())
