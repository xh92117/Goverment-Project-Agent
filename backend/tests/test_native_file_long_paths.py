"""Real Windows file effects beyond MAX_PATH, including guards and version reads."""
import hashlib
import os
from pathlib import Path

import pytest

from deerflow.sandbox.file_versions import local_file_version
from deerflow.uploads.manager import UnsafeUploadPathError, atomic_upload_file, list_files_in_dir, open_upload_file_no_symlink, write_upload_file_no_symlink

pytestmark = pytest.mark.skipif(os.name != "nt", reason="Windows long-path filesystem behavior")


def physical(path):
    # Independent test-side spelling; do not use the implementation being tested.
    return Path("\\\\?\\" + str(Path(path).absolute()))


def deep_directory(tmp_path):
    directory = tmp_path
    while len(str(directory)) < 285:
        directory /= "nested-" + "x" * 24
    physical(directory).mkdir(parents=True)
    return directory


def test_project_metadata_create_read_and_list_use_long_physical_paths(tmp_path):
    from fastapi import HTTPException

    from app.gateway.project_store import ProjectStore
    from deerflow.config.paths import Paths

    paths = Paths(str(deep_directory(tmp_path)))
    store = ProjectStore(owner_id="owner", paths=paths, strict_user_context=True)
    project = store.create_owned(name="Project", project_id="project")
    assert project.root_path == str(paths.user_projects_dir("owner") / "project")
    assert not project.root_path.startswith("\\\\?\\")
    assert store.get_owned("project") == project
    assert store.list_owned() == [project]
    assert physical(Path(project.root_path) / "outputs").is_dir()
    other = ProjectStore(owner_id="other", paths=paths, strict_user_context=True)
    with pytest.raises(HTTPException) as error:
        other.get_owned("project")
    assert error.value.status_code == 404


def test_atomic_long_destination_retains_logical_identity_and_real_version(tmp_path):
    directory = deep_directory(tmp_path)
    payload = "完整结果\n第二行".encode()
    path = write_upload_file_no_symlink(directory, "result.txt", payload)
    assert path == directory / "result.txt" and not str(path).startswith("\\\\?\\")
    assert physical(path).read_bytes() == payload
    assert local_file_version(path) == hashlib.sha256(payload).hexdigest()
    assert list_files_in_dir(directory)["files"][0]["path"] == str(path)
    write_upload_file_no_symlink(directory, path.name, b"updated")
    assert local_file_version(path) == hashlib.sha256(b"updated").hexdigest()
    assert not list(physical(directory).glob(".upload-*"))


@pytest.mark.parametrize("exists", [False, True])
def test_interrupted_long_write_never_publishes_partial_data(tmp_path, exists):
    directory = deep_directory(tmp_path)
    dest = directory / "result.txt"
    if exists:
        physical(dest).write_bytes(b"original")
    with pytest.raises(RuntimeError, match="interrupt"):
        with atomic_upload_file(directory, dest.name) as (logical, stream):
            assert logical == dest
            stream.write(b"partial")
            stream.flush()
            raise RuntimeError("interrupt")
    assert local_file_version(dest) == (hashlib.sha256(b"original").hexdigest() if exists else "absent")
    assert not list(physical(directory).glob(".upload-*"))


@pytest.mark.parametrize("link_kind", ["symlink", "hardlink"])
def test_long_destination_cannot_overwrite_a_link_target(tmp_path, link_kind):
    directory = deep_directory(tmp_path)
    outside = tmp_path / "protected.txt"
    outside.write_bytes(b"protected")
    dest = directory / "result.txt"
    if link_kind == "symlink":
        physical(dest).symlink_to(outside)
    else:
        os.link(outside, physical(dest))
    with pytest.raises(UnsafeUploadPathError):
        write_upload_file_no_symlink(directory, dest.name, b"overwrite")
    with pytest.raises(UnsafeUploadPathError):
        open_upload_file_no_symlink(directory, dest.name)
    with pytest.raises(PermissionError):
        local_file_version(dest)
    assert outside.read_bytes() == b"protected"


def test_relative_logical_paths_remain_relative(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    directory = Path("relative")
    directory.mkdir()
    dest = write_upload_file_no_symlink(directory, "result.txt", b"relative bytes")
    assert dest == directory / "result.txt" and not dest.is_absolute()
    assert local_file_version(dest) == hashlib.sha256(b"relative bytes").hexdigest()
    assert list_files_in_dir(directory)["files"][0]["path"] == str(dest)


@pytest.mark.parametrize("link_kind", ["symlink", "hardlink"])
def test_long_atomic_publish_rechecks_real_link_substitution_after_streaming(tmp_path, link_kind):
    directory = deep_directory(tmp_path)
    outside = tmp_path / "protected.txt"
    outside.write_bytes(b"protected")
    dest = directory / "result.txt"
    physical(dest).write_bytes(b"original")
    with pytest.raises(UnsafeUploadPathError):
        with atomic_upload_file(directory, dest.name) as (_, stream):
            stream.write(b"new result")
            physical(dest).unlink()
            if link_kind == "symlink":
                physical(dest).symlink_to(outside)
            else:
                os.link(outside, physical(dest))
    assert outside.read_bytes() == b"protected"
    assert not list(physical(directory).glob(".upload-*"))


def test_native_input_output_receipt_and_artifact_listing_agree_on_long_file(tmp_path, monkeypatch):
    from app.gateway.routers.artifacts import _scan_artifacts
    from app.ndt import conversation_files
    from app.ndt.approvals import current_tool_execution_id
    from deerflow.config.paths import Paths
    from deerflow.uploads.manager import ensure_private_upload_tree

    paths = Paths(str(deep_directory(tmp_path)))
    monkeypatch.setattr(conversation_files, "get_paths", lambda: paths)
    owner, thread, phase = "synthetic-owner", "synthetic-thread", "a" * 32
    directory = ensure_private_upload_tree(paths.base_dir, paths.thread_dir(thread, user_id=owner))
    assert directory == paths.sandbox_uploads_dir(thread, user_id=owner)
    write_upload_file_no_symlink(directory, "source.txt", "已授权输入".encode())
    assert conversation_files._text_snapshot(owner, thread, "source.txt")["text"] == "已授权输入"
    with pytest.raises(FileNotFoundError):
        conversation_files._text_snapshot("different-owner", thread, "source.txt")

    access = conversation_files.conversation_file_binding(owner=owner, thread_id=thread, project_id="", run_id="native-run",
                                                        phase_id=phase, filename="result.txt")
    assert not access["file_guard"]["path"].startswith("\\\\?\\")
    token = current_tool_execution_id.set("b" * 64)
    try:
        result = conversation_files._write_bound_text(access, "完整成果\n")
    finally:
        current_tool_execution_id.reset(token)
    actual = paths.sandbox_outputs_dir(thread, user_id=owner) / f"{phase}-result.txt"
    assert len(str(actual)) > 260
    expected = hashlib.sha256("完整成果\n".encode()).hexdigest()
    assert result["conversation_output"]["after_version"] == expected == local_file_version(actual)
    assert physical(actual).read_bytes() == "完整成果\n".encode()
    assert conversation_files._text_snapshot(owner, thread, actual.name, _directory=actual.parent)["content_hash"] == expected
    listing = _scan_artifacts(thread, actual.parent)
    assert len(listing.artifacts) == 1 and listing.artifacts[0].name == actual.name
    assert listing.artifacts[0].path == result["artifact_path"]
