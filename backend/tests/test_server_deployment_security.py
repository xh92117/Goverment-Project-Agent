"""Regression checks for production deployment controls and editable settings."""

import importlib.util
import json
import os
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import anyio
import pytest
import yaml
from fastapi import HTTPException
from pydantic import ValidationError

from app.gateway.env_file import env_path_for_config, read_env_file, write_env_values
from app.gateway.routers import models, settings
from deerflow.config.sandbox_config import SandboxConfig
from deerflow.config.settings_env import load_settings_env

requires_kubernetes = pytest.mark.skipif(importlib.util.find_spec("kubernetes") is None, reason="Dedicated provisioner dependency kubernetes is not installed")


def _settings_files(tmp_path, monkeypatch):
    deployment = tmp_path / ".env"
    editable = tmp_path / "settings.env"
    deployment.write_text("MINERU_API_TOKEN=old-parser-key\nADMIN_BOOTSTRAP_TOKEN=sealed-bootstrap\n", encoding="utf-8")
    monkeypatch.setenv("AGENT_BASE_SETTINGS_ENV_PATH", str(editable))
    monkeypatch.setenv("AGENT_BASE_DEPLOYMENT_ENV_PATH", str(deployment))
    return deployment, editable


def test_model_key_persists_separately_and_restores_after_restart(tmp_path, monkeypatch):
    deployment, editable = _settings_files(tmp_path, monkeypatch)
    before = deployment.read_bytes()
    config = tmp_path / "config.yaml"
    model = {"name": "example", "model": "test", "provider": "openai"}
    monkeypatch.setenv("OPENAI_API_KEY", "")

    models._externalize_model_api_key(config, model, "new-model-key")

    assert env_path_for_config(config) == editable
    assert model["api_key"] == "$OPENAI_API_KEY"
    assert deployment.read_bytes() == before
    monkeypatch.delenv("OPENAI_API_KEY")
    load_settings_env()
    assert os.environ["OPENAI_API_KEY"] == "new-model-key"


@pytest.mark.parametrize("key", ["ADMIN_BOOTSTRAP_TOKEN", "AUTH_JWT_SECRET", "AGENT_BASE_INTERNAL_AUTH_TOKEN", "PROVISIONER_AUTH_TOKEN", "PYTHONPATH", "AGENT_BASE_HOME"])
def test_writable_settings_cannot_override_deployment_controls(tmp_path, monkeypatch, key):
    _, editable = _settings_files(tmp_path, monkeypatch)
    monkeypatch.setenv(key, "sealed-value")
    monkeypatch.setenv("MODEL_EXAMPLE_API_KEY", "")
    editable.write_text(f'{key}=attacker-value\nMODEL_EXAMPLE_API_KEY="${{ADMIN_BOOTSTRAP_TOKEN}}"\n', encoding="utf-8")

    load_settings_env()

    assert os.environ[key] == "sealed-value"
    assert os.environ["MODEL_EXAMPLE_API_KEY"] == "${ADMIN_BOOTSTRAP_TOKEN}"
    with pytest.raises(HTTPException) as error:
        write_env_values(editable, {key: "rejected"})
    assert error.value.status_code == 400


def test_cleared_parser_key_stays_cleared_after_restart(tmp_path, monkeypatch):
    deployment, editable = _settings_files(tmp_path, monkeypatch)
    before = deployment.read_bytes()
    write_env_values(editable, {"MINERU_API_TOKEN": None, "MINERU_LANGUAGE": "en"})
    monkeypatch.setenv("MINERU_API_TOKEN", "old-parser-key")
    monkeypatch.setenv("MINERU_LANGUAGE", "ch")

    load_settings_env()

    assert os.environ["MINERU_API_TOKEN"] == ""
    assert read_env_file(editable)["MINERU_API_TOKEN"] == ""
    assert os.environ["MINERU_LANGUAGE"] == "en"
    assert deployment.read_bytes() == before
    if os.name != "nt":
        assert editable.stat().st_mode & 0o777 == 0o600


def test_parser_settings_api_still_saves_and_clears_sealed_credentials(tmp_path, monkeypatch):
    deployment, editable = _settings_files(tmp_path, monkeypatch)
    before = deployment.read_bytes()
    config = tmp_path / "config.yaml"
    config.write_text("models: []\n", encoding="utf-8")
    monkeypatch.setattr(settings.AppConfig, "resolve_config_path", staticmethod(lambda: config))
    monkeypatch.setattr(settings, "reload_app_config", lambda path: SimpleNamespace())
    for key in ("MINERU_API_TOKEN", "MINERU_API_BASE_URL", "MINERU_MODEL_VERSION", "MINERU_LANGUAGE", "MINERU_TIMEOUT_SECONDS", "MINERU_POLL_INTERVAL_SECONDS", "MINERU_MAX_WAIT_SECONDS"):
        monkeypatch.setenv(key, "")
    request = SimpleNamespace(state=SimpleNamespace(user=SimpleNamespace(system_role="admin")))
    body = settings.PdfParserSettingsUpdate(
        api_token="new-parser-key", api_base_url="https://mineru.example/", model_version="vlm",
        language="en", timeout_seconds=45, poll_interval_seconds=4, max_wait_seconds=1200, pdf_converter="auto",
    )
    result = anyio.run(settings.update_pdf_parser_settings, request, body)
    assert result.token_configured
    monkeypatch.setenv("MINERU_API_TOKEN", "old-parser-key")
    load_settings_env()
    assert os.environ["MINERU_API_TOKEN"] == "new-parser-key"
    cleared = anyio.run(settings.update_pdf_parser_settings, request, body.model_copy(update={"api_token": "", "clear_token": True}))
    assert not cleared.token_configured
    monkeypatch.setenv("MINERU_API_TOKEN", "old-parser-key")
    load_settings_env()
    assert os.environ["MINERU_API_TOKEN"] == ""
    assert deployment.read_bytes() == before
    assert "MINERU_API_BASE_URL=https://mineru.example" in editable.read_text(encoding="utf-8")


def test_existing_model_reference_cannot_rewrite_a_deployment_secret(tmp_path, monkeypatch):
    _, editable = _settings_files(tmp_path, monkeypatch)
    monkeypatch.setenv("MODEL_EXAMPLE_API_KEY", "")
    model = {"name": "example", "model": "test"}
    models._externalize_model_api_key(tmp_path / "config.yaml", model, "new-key", existing={"api_key": "$AUTH_JWT_SECRET"})
    assert model["api_key"] == "$MODEL_EXAMPLE_API_KEY"
    assert "AUTH_JWT_SECRET" not in editable.read_text(encoding="utf-8")


def test_production_paths_fail_before_persisting(tmp_path, monkeypatch):
    _, editable = _settings_files(tmp_path, monkeypatch)
    request = SimpleNamespace(state=SimpleNamespace(user=SimpleNamespace(system_role="admin")))
    root = tmp_path / "new-home"
    body = settings.RuntimePathSettingsUpdate(
        ndt_agent_home=str(root), runtime_home=str(root / "runtime"),
        workspace_root=str(root / "workspace"), knowledge_root=str(root / "knowledge"),
        drafts_root=str(root / "drafts"), projects_root=str(root / "projects"), logs_root=str(root / "logs"),
    )
    with pytest.raises(HTTPException) as error:
        anyio.run(settings.update_runtime_path_settings, request, body)
    assert error.value.status_code == 409
    assert str(error.value.detail).startswith("DEPLOYMENT_MANAGED_PATHS:")
    assert not editable.exists()


def test_server_sandbox_guard_keeps_local_and_remote_modes(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_BASE_ALLOW_LOCAL_CONTAINER_SANDBOX", "false")
    assert SandboxConfig(use="deerflow.sandbox.local:LocalSandboxProvider")
    assert SandboxConfig(use="deerflow.community.aio_sandbox:AioSandboxProvider", provisioner_url="http://provisioner:8002")
    with pytest.raises(ValidationError, match="does not expose the host Docker socket"):
        SandboxConfig(use="deerflow.community.aio_sandbox:AioSandboxProvider")
    monkeypatch.delenv("AGENT_BASE_ALLOW_LOCAL_CONTAINER_SANDBOX")
    assert SandboxConfig(use="deerflow.community.aio_sandbox:AioSandboxProvider")


def test_server_compose_has_sealed_env_and_no_gateway_docker_socket():
    repo = Path(__file__).resolve().parents[2]
    services = yaml.safe_load((repo / "docker/docker-compose.server.yaml").read_text(encoding="utf-8"))["services"]
    gateway = services["gateway"]
    assert "../.env:/app/backend/.env:ro" in gateway["volumes"]
    assert not any("docker.sock" in str(volume) for volume in gateway["volumes"])
    assert "no-new-privileges:true" in gateway["security_opt"]
    assert "AGENT_BASE_ALLOW_LOCAL_CONTAINER_SANDBOX=false" in gateway["environment"]
    assert any(volume.endswith(":/app/backend/settings.env:ro") for volume in services["worker"]["volumes"])
    assert services["gateway"]["env_file"] == ["../.env"]
    assert services["provisioner"]["profiles"] == ["provisioner"]
    assert "PROVISIONER_ALLOW_HOST_PATH=false" in services["provisioner"]["environment"]


def test_configured_settings_file_must_exist_and_be_readable(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_BASE_SETTINGS_ENV_PATH", str(tmp_path / "missing.env"))
    with pytest.raises(RuntimeError, match="must exist and be readable"):
        load_settings_env()

    def denied(*args, **kwargs):
        raise PermissionError("denied")

    monkeypatch.setattr(Path, "open", denied)
    with pytest.raises(RuntimeError, match="must exist and be readable"):
        load_settings_env()


@pytest.mark.skipif(shutil.which("docker") is None, reason="Docker Compose CLI not installed")
@pytest.mark.parametrize("internal_token", ["fixture-internal", ""])
def test_compose_cli_resolves_production_mounts_and_shared_tokens(tmp_path, internal_token):
    repo = Path(__file__).resolve().parents[2]
    empty_env = tmp_path / "deployment.env"
    empty_env.write_text("", encoding="utf-8")
    env = dict(os.environ)
    env.update({
        "ADMIN_BOOTSTRAP_TOKEN": "fixture-bootstrap", "PROVISIONER_AUTH_TOKEN": "fixture-provisioner",
        "AGENT_BASE_INTERNAL_AUTH_TOKEN": internal_token,
        "AGENT_BASE_REPO_ROOT": str(repo), "AGENT_BASE_HOME": str(tmp_path / "data"),
        "AGENT_BASE_SETTINGS_ENV_HOST_PATH": str(tmp_path / "settings.env"),
        "NDT_TELEGRAPHPOLE_LINUX_LICENSE_PATH": str(tmp_path / "license.lic"), "HOME": str(tmp_path / "home"),
    })
    result = subprocess.run(
        ["docker", "compose", "--env-file", str(empty_env), "--profile", "provisioner", "-f", str(repo / "docker/docker-compose.server.yaml"),
         "config", "--no-env-resolution", "--format", "json"],
        cwd=repo, env=env, capture_output=True, text=True, encoding="utf-8", check=False,
    )
    if not internal_token:
        assert result.returncode != 0
        assert "AGENT_BASE_INTERNAL_AUTH_TOKEN" in result.stderr
        return
    assert result.returncode == 0, result.stderr
    services = json.loads(result.stdout)["services"]
    gateway = services["gateway"]
    mounts = {volume["target"]: volume for volume in gateway["volumes"]}
    assert mounts["/app/backend/.env"]["read_only"]
    assert not mounts["/app/backend/settings.env"].get("read_only", False)
    assert "/var/run/docker.sock" not in mounts
    assert gateway["environment"]["ADMIN_BOOTSTRAP_TOKEN"] == "fixture-bootstrap"
    assert gateway["environment"]["AGENT_BASE_INTERNAL_AUTH_TOKEN"] == internal_token
    assert gateway["environment"]["AGENT_BASE_REQUIRE_INTERNAL_AUTH"] == "true"
    assert services["frontend"]["environment"]["AGENT_BASE_INTERNAL_AUTH_TOKEN"] == ""
    assert services["frontend"]["environment"]["DEER_FLOW_INTERNAL_AUTH_TOKEN"] == ""
    assert gateway["environment"]["PROVISIONER_AUTH_TOKEN"] == services["provisioner"]["environment"]["PROVISIONER_AUTH_TOKEN"]


@pytest.mark.parametrize("skills_pvc,userdata_pvc", [("", ""), ("skills", ""), ("", "userdata")])
@requires_kubernetes
def test_production_provisioner_refuses_hostpath_even_without_launcher(provisioner_module, monkeypatch, skills_pvc, userdata_pvc):
    monkeypatch.setenv("PROVISIONER_ALLOW_HOST_PATH", "false")
    monkeypatch.setattr(provisioner_module, "SKILLS_PVC_NAME", skills_pvc)
    monkeypatch.setattr(provisioner_module, "USERDATA_PVC_NAME", userdata_pvc)
    with pytest.raises(RuntimeError, match="hostPath volumes are disabled"):
        provisioner_module._build_volumes("thread-1", user_id="user-1")


@requires_kubernetes
def test_provisioner_rejects_missing_pvcs_before_cluster_initialization(provisioner_module, monkeypatch):
    monkeypatch.setenv("PROVISIONER_ALLOW_HOST_PATH", "false")
    monkeypatch.setenv("PROVISIONER_AUTH_TOKEN", "fixture-token")
    monkeypatch.setattr(provisioner_module, "SKILLS_PVC_NAME", "")
    monkeypatch.setattr(provisioner_module, "USERDATA_PVC_NAME", "")

    def unexpected_cluster_access():
        pytest.fail("Cluster initialization must not happen without the configured PVCs")

    monkeypatch.setattr(provisioner_module, "_wait_for_kubeconfig", unexpected_cluster_access)

    async def start():
        async with provisioner_module.lifespan(provisioner_module.app):
            pytest.fail("Provisioner must not become ready")

    with pytest.raises(RuntimeError, match="requires SKILLS_PVC_NAME and USERDATA_PVC_NAME"):
        anyio.run(start)


@requires_kubernetes
def test_production_provisioner_pods_only_use_pvcs_without_service_tokens(provisioner_module, monkeypatch):
    monkeypatch.setenv("PROVISIONER_ALLOW_HOST_PATH", "false")
    monkeypatch.setattr(provisioner_module, "SKILLS_PVC_NAME", "fixture-skills")
    monkeypatch.setattr(provisioner_module, "USERDATA_PVC_NAME", "fixture-userdata")
    pod = provisioner_module._build_pod("sandbox-1", "thread-1", user_id="user-1")
    assert all(volume.host_path is None for volume in pod.spec.volumes)
    assert [volume.persistent_volume_claim.claim_name for volume in pod.spec.volumes] == ["fixture-skills", "fixture-userdata"]
    assert pod.spec.automount_service_account_token is False
    assert pod.spec.containers[0].volume_mounts[1].sub_path == "agent-base/users/user-1/threads/thread-1/user-data"


@requires_kubernetes
def test_production_provisioner_does_not_reuse_existing_hostpath_pod(provisioner_module, monkeypatch):
    monkeypatch.setenv("PROVISIONER_ALLOW_HOST_PATH", "true")
    monkeypatch.setattr(provisioner_module, "SKILLS_PVC_NAME", "")
    monkeypatch.setattr(provisioner_module, "USERDATA_PVC_NAME", "")
    pod = provisioner_module._build_pod("sandbox-1", "thread-1")
    pod.status = provisioner_module.k8s_client.V1PodStatus(phase="Running")
    monkeypatch.setattr(provisioner_module, "core_v1", SimpleNamespace(read_namespaced_pod=lambda *args: pod))
    assert provisioner_module._get_pod_phase("sandbox-1") == "Running"
    monkeypatch.setenv("PROVISIONER_ALLOW_HOST_PATH", "false")
    with pytest.raises(HTTPException) as error:
        provisioner_module._get_pod_phase("sandbox-1")
    assert error.value.status_code == 409
    assert str(error.value.detail).startswith("SANDBOX_HOST_PATH_DISABLED:")

    # All existing-Pod response paths share the guard; deletion remains usable.
    service = SimpleNamespace(
        metadata=SimpleNamespace(labels={"sandbox-id": "sandbox-1"}),
        spec=SimpleNamespace(ports=[SimpleNamespace(name="http", node_port=30001)]),
    )
    deleted = []
    monkeypatch.setattr(provisioner_module, "core_v1", SimpleNamespace(
        read_namespaced_pod=lambda *args: pod,
        read_namespaced_service=lambda *args: service,
        list_namespaced_service=lambda *args, **kwargs: SimpleNamespace(items=[service]),
        delete_namespaced_pod=lambda *args: deleted.append("pod"),
        delete_namespaced_service=lambda *args: deleted.append("service"),
    ))
    request = provisioner_module.CreateSandboxRequest(sandbox_id="sandbox-1", thread_id="thread-1", user_id="user-1")
    for endpoint, args in ((provisioner_module.create_sandbox, (request,)),
                           (provisioner_module.get_sandbox, ("sandbox-1",)),
                           (provisioner_module.list_sandboxes, ())):
        with pytest.raises(HTTPException) as error:
            anyio.run(endpoint, *args)
        assert error.value.status_code == 409
    result = anyio.run(provisioner_module.destroy_sandbox, "sandbox-1")
    assert result["ok"]
    assert deleted == ["service", "pod"]

