"""Offline upload error and file-permission security regression checks."""

import asyncio
import stat
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from _router_auth_helpers import make_authed_test_app
from fastapi import UploadFile
from fastapi.testclient import TestClient

from app.gateway.deps import get_config
from app.gateway.routers import uploads
from deerflow.uploads import manager

_SECRET = "private-token=upload-regression-secret /private/operator/config.yaml"


def _provider(*, mounted=True, permission_adjustment=False):
    return SimpleNamespace(
        uses_thread_data_mounts=mounted,
        needs_upload_permission_adjustment=permission_adjustment,
        upload_file_group_id=None,
        prepare_uploads_directory=MagicMock(),
        acquire=MagicMock(return_value="sandbox-test"),
        get=MagicMock(return_value=MagicMock()),
    )


def _upload_app():
    app = make_authed_test_app()
    config = SimpleNamespace(uploads={"auto_convert_documents": True})
    app.dependency_overrides[get_config] = lambda: config
    app.include_router(uploads.router)
    return app


def test_upload_write_error_has_safe_http_response_and_diagnostics(tmp_path, caplog):
    with (
        patch.object(uploads, "ensure_uploads_dir", return_value=tmp_path),
        patch.object(uploads, "get_sandbox_provider", return_value=_provider()),
        patch.object(uploads, "_write_upload_file_with_limits", AsyncMock(side_effect=OSError(_SECRET))),
        TestClient(_upload_app()) as client,
    ):
        response = client.post("/api/threads/security-thread/uploads", files={"files": ("report.pdf", b"data")})
    assert response.status_code == 500
    assert response.json() == {"detail": {"code": "UPLOAD_FAILED", "message": "Failed to upload files."}}
    assert _SECRET not in response.text
    assert _SECRET not in caplog.text
    assert "OSError" in caplog.text


@pytest.mark.parametrize("stage", ["directory", "provider", "acquire", "get", "convert", "chmod", "read", "sync"])
def test_upload_error_boundary_covers_preparation_and_finalization(tmp_path, caplog, stage):
    provider = _provider(mounted=stage not in {"acquire", "get", "read", "sync"})
    error = RuntimeError(_SECRET)
    failure_patches = {
        "directory": patch.object(uploads, "ensure_uploads_dir", side_effect=error),
        "provider": patch.object(uploads, "get_sandbox_provider", side_effect=error),
        "acquire": patch.object(provider, "acquire", side_effect=error),
        "get": patch.object(provider, "get", side_effect=error),
        "convert": patch.object(uploads, "convert_file_to_markdown", AsyncMock(side_effect=error)),
        "chmod": patch.object(uploads, "set_upload_permissions", side_effect=error),
        "read": patch.object(Path, "read_bytes", side_effect=error),
        "sync": patch.object(provider.get.return_value, "update_file", side_effect=error),
    }
    with (
        patch.object(uploads, "ensure_uploads_dir", return_value=tmp_path),
        patch.object(uploads, "get_sandbox_provider", return_value=provider),
        failure_patches[stage],
        TestClient(_upload_app()) as client,
    ):
        response = client.post("/api/threads/security-thread/uploads", files={"files": ("report.pdf", b"data")})
    assert response.status_code == 500
    assert response.json() == {"detail": {"code": "UPLOAD_FAILED", "message": "Failed to upload files."}}
    assert _SECRET not in response.text + caplog.text
    assert not (tmp_path / "report.pdf").exists()


@pytest.mark.parametrize("lookup_failure", [False, True])
def test_delete_error_has_safe_http_response_and_diagnostics(tmp_path, caplog, lookup_failure):
    error = OSError(_SECRET)
    with (
        patch.object(uploads, "get_uploads_dir", side_effect=error if lookup_failure else None, return_value=tmp_path),
        patch.object(uploads, "delete_file_safe", side_effect=error),
        TestClient(_upload_app()) as client,
    ):
        response = client.delete("/api/threads/security-thread/uploads/report.pdf")
    assert response.status_code == 500
    assert response.json() == {"detail": {"code": "DELETE_FAILED", "message": "Failed to delete file."}}
    assert _SECRET not in response.text + caplog.text
    assert "OSError" in caplog.text


def test_list_error_has_safe_http_response_and_diagnostics(tmp_path, caplog):
    with (
        patch.object(uploads, "get_uploads_dir", return_value=tmp_path),
        patch.object(uploads, "list_files_in_dir", side_effect=OSError(_SECRET)),
        TestClient(_upload_app()) as client,
    ):
        response = client.get("/api/threads/security-thread/uploads/list")
    assert response.status_code == 500
    assert response.json() == {"detail": {"code": "LIST_FAILED", "message": "Failed to list uploaded files."}}
    assert _SECRET not in response.text + caplog.text


@pytest.mark.parametrize("method", ["post", "delete", "get"])
def test_upload_routes_keep_thread_owner_denial(method, tmp_path, monkeypatch):
    monkeypatch.setenv("GATEWAY_ENABLE_LOCAL_AUTH", "true")
    app = make_authed_test_app(owner_check_passes=False)
    app.dependency_overrides[get_config] = lambda: SimpleNamespace()
    app.include_router(uploads.router)
    suffix = {"post": "", "delete": "/report.txt", "get": "/list"}[method]
    with (
        patch.object(uploads, "ensure_uploads_dir", return_value=tmp_path) as ensure,
        patch.object(uploads, "get_uploads_dir", return_value=tmp_path) as get,
        TestClient(app) as client,
    ):
        kwargs = {"files": {"files": ("report.txt", b"data")}} if method == "post" else {}
        response = getattr(client, method)(f"/api/threads/security-thread/uploads{suffix}", **kwargs)
    assert response.status_code == 404
    ensure.assert_not_called()
    get.assert_not_called()


@pytest.mark.parametrize("status", [400, 413])
def test_upload_validation_failure_remains_client_error(tmp_path, status):
    from fastapi import HTTPException

    with (
        patch.object(uploads, "ensure_uploads_dir", return_value=tmp_path),
        patch.object(uploads, "get_sandbox_provider", return_value=_provider()),
        patch.object(uploads, "_write_upload_file_with_limits", AsyncMock(side_effect=HTTPException(status, "safe validation"))),
        TestClient(_upload_app()) as client,
    ):
        response = client.post("/api/threads/security-thread/uploads", files={"files": ("report.txt", b"data")})
    assert response.status_code == status
    assert response.json() == {"detail": "safe validation"}


def test_delete_missing_file_remains_404(tmp_path):
    with patch.object(uploads, "get_uploads_dir", return_value=tmp_path), TestClient(_upload_app()) as client:
        response = client.delete("/api/threads/security-thread/uploads/missing.txt")
    assert response.status_code == 404


def test_cleanup_error_keeps_original_limit_rejection_and_safe_logs(tmp_path, caplog):
    from fastapi import HTTPException

    file = UploadFile(filename="large.txt", file=BytesIO(b"too large"))
    with patch.object(uploads.os, "unlink", side_effect=PermissionError(_SECRET)):
        with pytest.raises(HTTPException) as error:
            asyncio.run(uploads._write_upload_file_with_limits(
                file, uploads_dir=tmp_path, display_filename="large.txt", max_single_file_size=1, max_total_size=1, total_size=0,
            ))
    assert error.value.status_code == 413
    assert _SECRET not in caplog.text
    assert "cleanup" in caplog.text


@pytest.mark.parametrize(("mode", "links"), [(stat.S_IFLNK, 1), (stat.S_IFREG, 2)])
def test_atomic_publish_checks_the_destination_again_after_writing(tmp_path, monkeypatch, mode, links):
    from deerflow.filesystem import io_path
    from deerflow.uploads.manager import UnsafeUploadPathError, atomic_upload_file

    dest = tmp_path / "original.txt"
    dest.write_bytes(b"previous version")
    lstat = type(dest).lstat
    with pytest.raises(UnsafeUploadPathError, match="exclusive regular file"):
        with atomic_upload_file(tmp_path, dest.name) as (_, stream):
            stream.write(b"next version")
            monkeypatch.setattr(type(dest), "lstat", lambda path: SimpleNamespace(st_mode=mode, st_nlink=links) if path in {dest, io_path(dest)} else lstat(path))
    assert dest.read_bytes() == b"previous version"


def _permission_os(*, mode=stat.S_IFREG | 0o777, links=1, owner=100):
    return SimpleNamespace(
        name="posix", O_RDONLY=0, O_NOFOLLOW=0x20000, O_NONBLOCK=0x800, O_DIRECTORY=0x10000,
        open=MagicMock(return_value=13), fstat=MagicMock(return_value=SimpleNamespace(st_mode=mode, st_nlink=links, st_uid=owner)),
        geteuid=MagicMock(return_value=100),
        fchown=MagicMock(), fchmod=MagicMock(), close=MagicMock(),
    )


def test_upload_permissions_do_not_grant_world_access():
    permission_os = _permission_os()
    with patch.object(manager, "os", permission_os):
        uploads._make_file_sandbox_writable("test-upload.txt", group_id=2200)
        uploads._make_file_sandbox_readable("test-upload.txt", group_id=2200)
    assert [call.args[1] for call in permission_os.fchmod.call_args_list] == [0o660, 0o640]
    permission_os.fchown.assert_called_with(13, -1, 2200)
    assert all(call.args[1] & permission_os.O_NOFOLLOW for call in permission_os.open.call_args_list)


@pytest.mark.parametrize("group_id", [None, 2200])
@pytest.mark.parametrize("directory", [False, True])
def test_permission_modes_and_fd_cleanup(group_id, directory):
    permission_os = _permission_os(mode=(stat.S_IFDIR if directory else stat.S_IFREG) | 0o7777)
    with patch.object(manager, "os", permission_os):
        manager.set_upload_permissions("test-upload", group_id=group_id, directory=directory)
    expected_mode = (0o770 if group_id else 0o700) if directory else (0o660 if group_id else 0o600)
    permission_os.fchmod.assert_called_once_with(13, expected_mode)
    permission_os.close.assert_called_once_with(13)
    assert bool(permission_os.open.call_args.args[1] & permission_os.O_DIRECTORY) is directory


@pytest.mark.parametrize("mode,links,directory", [
    (stat.S_IFLNK, 1, False), (stat.S_IFIFO, 1, False), (stat.S_IFDIR, 1, False),
    (stat.S_IFREG, 2, False), (stat.S_IFREG, 1, True), (stat.S_IFLNK, 1, True),
])
def test_permissions_reject_unsafe_targets_without_chgrp_or_chmod(mode, links, directory):
    permission_os = _permission_os(mode=mode, links=links)
    with patch.object(manager, "os", permission_os), pytest.raises(manager.UnsafeUploadPathError):
        manager.set_upload_permissions("unsafe-target", group_id=2200, directory=directory)
    permission_os.fchown.assert_not_called()
    permission_os.fchmod.assert_not_called()
    permission_os.close.assert_called_once_with(13)


def test_group_failure_does_not_fall_back_to_world_permissions():
    permission_os = _permission_os()
    permission_os.fchown.side_effect = PermissionError(_SECRET)
    with patch.object(manager, "os", permission_os), pytest.raises(PermissionError):
        manager.set_upload_permissions("test-upload", group_id=2200)
    permission_os.fchmod.assert_not_called()
    permission_os.close.assert_called_once_with(13)


@pytest.mark.parametrize("directory", [False, True])
def test_permissions_reject_foreign_owner_before_any_change(directory):
    permission_os = _permission_os(mode=(stat.S_IFDIR if directory else stat.S_IFREG) | 0o777, owner=200)
    with patch.object(manager, "os", permission_os), pytest.raises(manager.UnsafeUploadPathError, match="owned"):
        manager.set_upload_permissions("foreign-owner", group_id=2200, directory=directory)
    permission_os.fchown.assert_not_called()
    permission_os.fchmod.assert_not_called()
    permission_os.close.assert_called_once_with(13)


def test_upload_rejects_foreign_owner_before_truncation(tmp_path):
    import os

    destination = tmp_path / "report.txt"
    destination.write_bytes(b"preserved contents")
    permission_os = _permission_os(owner=200)
    permission_os.O_WRONLY = 1
    permission_os.O_CREAT = 0x40
    permission_os.lstat = os.lstat
    permission_os.ftruncate = MagicMock()
    with patch.object(manager, "os", permission_os), pytest.raises(manager.UnsafeUploadPathError, match="owned"):
        manager.open_upload_file_no_symlink(tmp_path, "report.txt")
    permission_os.ftruncate.assert_not_called()
    permission_os.close.assert_called_once_with(13)
    assert destination.read_bytes() == b"preserved contents"


@pytest.mark.parametrize("previous_mode", [0o666, 0o660])
def test_existing_upload_is_private_before_new_content_is_written(tmp_path, previous_mode):
    import os

    destination = tmp_path / "report.txt"
    destination.write_bytes(b"old contents")
    permission_os = _permission_os(mode=stat.S_IFREG | previous_mode)
    permission_os.O_WRONLY = 1
    permission_os.O_CREAT = 0x40
    permission_os.lstat = os.lstat
    events = MagicMock()
    events.attach_mock(permission_os.fchmod, "restrict")
    permission_os.ftruncate = MagicMock()
    events.attach_mock(permission_os.ftruncate, "truncate")
    permission_os.fdopen = MagicMock(return_value=BytesIO())
    with patch.object(manager, "os", permission_os):
        _, stream = manager.open_upload_file_no_symlink(tmp_path, "report.txt")
        stream.close()
    assert [call[0] for call in events.mock_calls] == ["restrict", "truncate"]
    permission_os.fchmod.assert_called_once_with(13, 0o600)


@pytest.mark.parametrize("group_id", [0, -1, True, "2200", 22.5])
def test_permissions_require_explicit_positive_integer_group(group_id):
    with pytest.raises(ValueError):
        manager.set_upload_permissions("test-upload", group_id=group_id)


def test_windows_mounted_group_permissions_fail_explicitly(tmp_path):
    with patch.object(manager, "os", SimpleNamespace(name="nt")), pytest.raises(PermissionError):
        manager.set_upload_permissions(tmp_path, group_id=2200, directory=True)


def test_conversion_error_logs_remain_safe(tmp_path, caplog):
    from deerflow.utils import file_conversion

    path = tmp_path / "report.pdf"
    path.write_bytes(b"offline-test")
    with patch.object(file_conversion, "_do_convert", side_effect=RuntimeError(_SECRET)):
        assert asyncio.run(file_conversion.convert_file_to_markdown(path)) is None
    assert _SECRET not in caplog.text
    assert "RuntimeError" in caplog.text


def test_pymupdf_fallback_logs_remain_safe(tmp_path, caplog, monkeypatch):
    import sys
    from deerflow.utils import file_conversion

    monkeypatch.setitem(sys.modules, "pymupdf4llm", SimpleNamespace(to_markdown=MagicMock(side_effect=RuntimeError(_SECRET))))
    assert file_conversion._convert_pdf_with_pymupdf4llm(tmp_path / "report.pdf") is None
    assert _SECRET not in caplog.text
    assert "RuntimeError" in caplog.text


@pytest.mark.parametrize("link_type", ["symlink", "hardlink"])
def test_converted_output_rejects_link_without_changing_existing_content(tmp_path, link_type):
    from deerflow.utils import file_conversion

    source = tmp_path / "report.pdf"
    source.write_bytes(b"synthetic document")
    existing = tmp_path / "protected.txt"
    existing.write_bytes(b"preserved contents")
    converted = source.with_suffix(".md")
    if link_type == "symlink":
        converted.symlink_to(existing)
    else:
        converted.hardlink_to(existing)
    with patch.object(file_conversion, "_do_convert", return_value="# converted text"):
        assert asyncio.run(file_conversion.convert_file_to_markdown(source)) is None
    assert existing.read_bytes() == b"preserved contents"


@pytest.mark.parametrize("component", ["threads", "security-thread", "user-data", "uploads"])
def test_upload_directory_ancestry_rejects_symlinks(tmp_path, component):
    from deerflow.config.paths import Paths

    paths = Paths(base_dir=tmp_path / "runtime")
    thread_dir = paths.thread_dir("security-thread", user_id="security-user")
    targets = {
        "threads": thread_dir.parent, "security-thread": thread_dir,
        "user-data": thread_dir / "user-data", "uploads": thread_dir / "user-data" / "uploads",
    }
    target = targets[component]
    target.parent.mkdir(parents=True, exist_ok=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "protected.txt").write_text("unchanged", encoding="utf-8")
    target.symlink_to(outside, target_is_directory=True)
    with pytest.raises((manager.UnsafeUploadPathError, OSError)):
        manager.ensure_private_upload_tree(paths.base_dir, thread_dir)
    assert (outside / "protected.txt").read_text(encoding="utf-8") == "unchanged"
    assert sorted(path.name for path in outside.iterdir()) == ["protected.txt"]


def test_directory_permission_rejection_has_safe_http_error(tmp_path, caplog):
    provider = _provider()
    provider.prepare_uploads_directory.side_effect = PermissionError(_SECRET)
    with (
        patch.object(uploads, "ensure_uploads_dir", return_value=tmp_path),
        patch.object(uploads, "get_sandbox_provider", return_value=provider),
        TestClient(_upload_app()) as client,
    ):
        response = client.post("/api/threads/security-thread/uploads", files={"files": ("report.txt", b"data")})
    assert response.status_code == 500
    assert response.json()["detail"]["code"] == "UPLOAD_FAILED"
    assert _SECRET not in caplog.text + response.text


def test_aio_file_sync_logs_remain_safe(caplog):
    import importlib
    import threading

    module = importlib.import_module("deerflow.community.aio_sandbox.aio_sandbox")
    sandbox = module.AioSandbox.__new__(module.AioSandbox)
    sandbox._lock = threading.Lock()
    sandbox._client = SimpleNamespace(file=SimpleNamespace(write_file=MagicMock(side_effect=RuntimeError(_SECRET))))
    with pytest.raises(RuntimeError):
        sandbox.update_file("/mnt/user-data/uploads/report.txt", b"offline-test")
    assert _SECRET not in caplog.text
    assert "RuntimeError" in caplog.text


@pytest.mark.parametrize("group_id", [None, 0, -1, True, "2200"])
def test_mounted_aio_upload_requires_dedicated_group(group_id):
    import importlib

    module = importlib.import_module("deerflow.community.aio_sandbox.aio_sandbox_provider")
    provider = module.AioSandboxProvider.__new__(module.AioSandboxProvider)
    provider._config = {"upload_gid": group_id}
    provider._backend = module.LocalContainerBackend.__new__(module.LocalContainerBackend)
    with pytest.raises(ValueError):
        assert provider.upload_file_group_id


def test_mounted_aio_uses_configured_group_and_remote_rpc_has_no_host_group():
    import importlib

    module = importlib.import_module("deerflow.community.aio_sandbox.aio_sandbox_provider")
    provider = module.AioSandboxProvider.__new__(module.AioSandboxProvider)
    provider._config = {"upload_gid": 2200}
    provider._backend = module.LocalContainerBackend.__new__(module.LocalContainerBackend)
    assert provider.upload_file_group_id == 2200
    provider._backend = SimpleNamespace()
    assert provider.upload_file_group_id is None


@pytest.mark.parametrize("group_id", [0, -1, True, "2200", 22.5])
def test_sandbox_upload_config_requires_strict_positive_gid(group_id):
    from pydantic import ValidationError
    from deerflow.config.sandbox_config import SandboxConfig

    with pytest.raises(ValidationError):
        SandboxConfig(use="deerflow.sandbox.local:LocalSandboxProvider", upload_gid=group_id)


def _local_backend():
    import importlib

    module = importlib.import_module("deerflow.community.aio_sandbox.local_backend")
    backend = module.LocalContainerBackend.__new__(module.LocalContainerBackend)
    backend._runtime = "docker"
    backend._upload_gid = 2200
    backend._image = "offline-sandbox:fixture"
    backend._environment = {}
    backend._config_mounts = []
    return module, backend


def test_new_local_container_has_explicit_supplementary_upload_group():
    module, backend = _local_backend()
    with patch.object(module.subprocess, "run", return_value=SimpleNamespace(stdout="fixture-container")) as run:
        assert backend._start_container("sandbox-fixture", 18080) == "fixture-container"
    command = run.call_args.args[0]
    assert command[command.index("--group-add") + 1] == "2200"


@pytest.mark.parametrize("groups", ["[]", "null", '["0"]', '["other"]', "invalid"])
def test_existing_container_without_upload_group_is_refused_without_destroying(groups):
    module, backend = _local_backend()
    with patch.object(module.subprocess, "run", return_value=SimpleNamespace(stdout=groups, returncode=0)) as run:
        with pytest.raises(PermissionError, match="recreate"):
            backend.require_upload_group("existing-container")
    assert run.call_count == 1
    assert run.call_args.args[0][:2] == ["docker", "inspect"]


def test_existing_container_with_upload_group_can_be_reused():
    module, backend = _local_backend()
    with patch.object(module.subprocess, "run", return_value=SimpleNamespace(stdout='["2200"]', returncode=0)):
        backend.require_upload_group("existing-container")


def test_warm_pool_reuse_keeps_incompatible_container_untouched():
    import importlib
    import threading

    module = importlib.import_module("deerflow.community.aio_sandbox.aio_sandbox_provider")
    provider = module.AioSandboxProvider.__new__(module.AioSandboxProvider)
    provider._backend = module.LocalContainerBackend.__new__(module.LocalContainerBackend)
    provider._backend.require_upload_group = MagicMock(side_effect=PermissionError("recreate when idle"))
    provider._backend.destroy = MagicMock()
    provider._lock = threading.Lock()
    info = SimpleNamespace(container_name="existing-container")
    provider._warm_pool = {"sandbox-fixture": (info, 0)}
    with pytest.raises(PermissionError):
        provider._reclaim_warm_pool_sandbox("security-thread", "sandbox-fixture")
    assert provider._warm_pool == {"sandbox-fixture": (info, 0)}
    provider._backend.destroy.assert_not_called()


def test_client_upload_does_not_copy_source_permissions(tmp_path):
    import os
    from deerflow.client import DeerFlowClient
    from deerflow.sandbox import sandbox_provider

    source = tmp_path / "source" / "report.txt"
    source.parent.mkdir()
    source.write_bytes(b"safe offline contents")
    source.chmod(0o777)
    destination = tmp_path / "uploads"
    destination.mkdir()
    with (
        patch("deerflow.client.ensure_uploads_dir", return_value=destination),
        patch.object(sandbox_provider, "get_sandbox_provider", return_value=_provider()),
        patch.object(manager, "set_upload_permissions", wraps=manager.set_upload_permissions) as permissions,
    ):
        result = DeerFlowClient.__new__(DeerFlowClient).upload_files("security-thread", [source])
    assert result["success"] is True
    assert (destination / "report.txt").read_bytes() == source.read_bytes()
    permissions.assert_called_once_with(destination / "report.txt", group_id=None)
    if os.name != "nt":
        assert (destination / "report.txt").stat().st_mode & 0o777 == 0o600


def test_client_upload_rejects_symlink_destination_without_touching_outside(tmp_path):
    from deerflow.client import DeerFlowClient
    from deerflow.sandbox import sandbox_provider

    source = tmp_path / "source" / "report.txt"
    source.parent.mkdir()
    source.write_bytes(b"new upload")
    destination = tmp_path / "uploads"
    destination.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_bytes(b"protected contents")
    (destination / "report.txt").symlink_to(outside)
    with (
        patch("deerflow.client.ensure_uploads_dir", return_value=destination),
        patch.object(sandbox_provider, "get_sandbox_provider", return_value=_provider()),
        pytest.raises(manager.UnsafeUploadPathError),
    ):
        DeerFlowClient.__new__(DeerFlowClient).upload_files("security-thread", [source])
    assert outside.read_bytes() == b"protected contents"


def test_client_upload_keeps_same_file_guard_without_truncation(tmp_path):
    import shutil
    from deerflow.client import DeerFlowClient
    from deerflow.sandbox import sandbox_provider

    source = tmp_path / "report.txt"
    source.write_bytes(b"protected contents")
    with (
        patch("deerflow.client.ensure_uploads_dir", return_value=tmp_path),
        patch.object(sandbox_provider, "get_sandbox_provider", return_value=_provider()),
        pytest.raises(shutil.SameFileError),
    ):
        DeerFlowClient.__new__(DeerFlowClient).upload_files("security-thread", [source])
    assert source.read_bytes() == b"protected contents"


def test_client_source_open_failure_preserves_existing_upload(tmp_path, monkeypatch):
    from deerflow.client import DeerFlowClient
    from deerflow.sandbox import sandbox_provider

    source = tmp_path / "source" / "report.txt"
    source.parent.mkdir()
    source.write_bytes(b"new contents")
    destination = tmp_path / "uploads"
    destination.mkdir()
    existing = destination / "report.txt"
    existing.write_bytes(b"preserved contents")
    original_open = Path.open

    def source_open(path, *args, **kwargs):
        if path == source:
            raise PermissionError("unreadable source")
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", source_open)
    with (
        patch("deerflow.client.ensure_uploads_dir", return_value=destination),
        patch.object(sandbox_provider, "get_sandbox_provider", return_value=_provider()),
        pytest.raises(PermissionError),
    ):
        DeerFlowClient.__new__(DeerFlowClient).upload_files("security-thread", [source])
    assert existing.read_bytes() == b"preserved contents"


def test_upload_directory_uses_current_account_context(tmp_path):
    from deerflow.config.paths import Paths
    from deerflow.runtime.user_context import reset_current_user, set_current_user

    paths = Paths(base_dir=tmp_path / "runtime")
    with patch.object(manager, "get_paths", return_value=paths):
        results = []
        for account in ("security-account-a", "security-account-b"):
            token = set_current_user(SimpleNamespace(id=account))
            try:
                results.append(manager.ensure_uploads_dir("same-thread"))
            finally:
                reset_current_user(token)
    assert results[0] != results[1]
    assert results == [paths.sandbox_uploads_dir("same-thread", user_id=account) for account in ("security-account-a", "security-account-b")]
