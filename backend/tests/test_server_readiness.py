"""Execute the production readiness commands without containers or credentials."""

from __future__ import annotations

import os
import shutil
import socket
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
SERVICES = yaml.safe_load((ROOT / "docker/docker-compose.server.yaml").read_text(encoding="utf-8"))["services"]


@contextmanager
def local_response(status: int | None):
    release = threading.Event()
    received: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            received.append(self.path)
            if status is None:
                release.wait(15)
                return
            self.send_response(status)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    try:
        yield server.server_port, received
    finally:
        release.set()
        server.shutdown()
        server.server_close()
        worker.join(timeout=2)
        assert not worker.is_alive()


def execute_probe(service: str, port: int):
    command = SERVICES[service]["healthcheck"]["test"]
    assert command[0] == "CMD"
    command = command[1:].copy()
    if service == "frontend":
        executable = shutil.which("node")
        assert executable, "Node.js is required to execute the shipped frontend healthcheck"
        old_port = "3000"
    else:
        assert command[0] == "/app/backend/.venv/bin/python"
        executable = sys.executable
        old_port = "8001"
    command[0] = executable
    # Only replace the container port; execute the actual shipped program.
    assert command[-1].count(old_port) == 1
    command[-1] = command[-1].replace(old_port, str(port))
    env = dict(os.environ)
    env.update({
        "HTTP_PROXY": "http://127.0.0.1:1", "HTTPS_PROXY": "http://127.0.0.1:1",
        "http_proxy": "http://127.0.0.1:1", "https_proxy": "http://127.0.0.1:1",
        "NO_PROXY": "", "no_proxy": "",
    })
    return subprocess.run(command, env=env, capture_output=True, text=True, encoding="utf-8", timeout=8, check=False)


@pytest.mark.parametrize("service,path", [("frontend", "/login"), ("gateway", "/health")])
@pytest.mark.parametrize("status", [200, 204, 302, 401, 500, 503])
def test_readiness_requires_actual_200_without_environment_proxy(service, path, status):
    with local_response(status) as (port, received):
        result = execute_probe(service, port)
    assert received == [path]
    assert (result.returncode == 0) is (status == 200), result.stderr


@pytest.mark.parametrize("service", ["frontend", "gateway"])
def test_readiness_timeout_exits_with_failure(service):
    with local_response(None) as (port, received):
        started = time.monotonic()
        result = execute_probe(service, port)
        elapsed = time.monotonic() - started
    assert result.returncode != 0
    assert received
    assert 4 <= elapsed < 8


@pytest.mark.parametrize("service", ["frontend", "gateway"])
def test_readiness_connection_refused_exits_with_failure(service):
    with socket.socket() as unused_port:
        unused_port.bind(("127.0.0.1", 0))
        result = execute_probe(service, unused_port.getsockname()[1])
    assert result.returncode != 0


def test_frontend_and_gateway_healthchecks_are_bounded_and_gate_dependents():
    for service in ("frontend", "gateway"):
        probe = SERVICES[service]["healthcheck"]
        assert probe["test"][0] == "CMD"
        assert probe["interval"] == "10s"
        assert probe["timeout"] == "6s"
        assert probe["start_period"] == "60s"
        assert probe["retries"] == 6
        assert SERVICES["nginx"]["depends_on"][service]["condition"] == "service_healthy"
    assert SERVICES["worker"]["depends_on"]["gateway"]["condition"] == "service_healthy"
    assert "healthcheck" not in SERVICES["worker"]


def test_readiness_keeps_process_restart_and_single_gateway_policy():
    assert "--workers 1" in SERVICES["gateway"]["command"]
    for service in ("gateway", "frontend", "worker", "nginx", "qdrant"):
        assert SERVICES[service]["restart"] == "unless-stopped"
        assert not any("docker.sock" in str(volume) for volume in SERVICES[service].get("volumes", []))
    assert set(SERVICES) == {"gateway", "frontend", "worker", "nginx", "provisioner", "qdrant"}
    assert not SERVICES["qdrant"].get("ports")
    assert SERVICES["qdrant"]["networks"] == ["vectors"]
    assert "qdrant-data:/qdrant/storage" in SERVICES["qdrant"]["volumes"]
    assert SERVICES["gateway"]["depends_on"]["qdrant"]["condition"] == "service_healthy"


def test_probe_endpoints_and_executables_exist_in_production_images():
    frontend_image = (ROOT / "frontend/Dockerfile").read_text(encoding="utf-8")
    backend_image = (ROOT / "backend/Dockerfile").read_text(encoding="utf-8")
    assert "FROM ${NODE_IMAGE} AS prod" in frontend_image
    assert (ROOT / "frontend/src/app/(auth)/login/page.tsx").is_file()
    assert "COPY --from=builder /app/backend /app/backend" in backend_image
    assert '@app.get("/health"' in (ROOT / "backend/app/gateway/app.py").read_text(encoding="utf-8")
