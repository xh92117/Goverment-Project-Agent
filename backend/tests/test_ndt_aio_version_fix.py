"""Aio SDK-boundary regressions; no running container or remote server needed."""

import asyncio
import hashlib
import json
import posixpath
import shlex
import time
from types import SimpleNamespace
import threading

import pytest

from deerflow.community.aio_sandbox.aio_sandbox import AioSandbox
from deerflow.sandbox import tools
from deerflow.sandbox.file_versions import approved_file_versions


@pytest.fixture
def aio_file(monkeypatch):
    state = {"content": "original", "writes": [], "canonical_requests": [], "symlink": False, "bad_response": False}
    canonical = "/mnt/user-data/outputs/file.txt"

    def execute(command, **kwargs):
        if command.startswith("python3 "):
            tokens = shlex.split(command)
            assert tokens[:2] == ["python3", "-c"]
            assert "os.path.realpath" in tokens[2]
            path = tokens[3]
            state["canonical_requests"].append(path)
            # The SDK boundary emulates a POSIX container; the production
            # provider method, version parser, locks and writers remain real.
            resolved = posixpath.normpath(path.replace("/output-link/", "/outputs/"))
            if resolved.endswith("/file-link.txt"):
                resolved = canonical
            output = "Error: remote path resolution unavailable" if state["bad_response"] else json.dumps({"path": resolved, "symlink": state["symlink"]})
        else:
            assert "sha256sum -- " + shlex.quote(canonical) in command
            output = hashlib.sha256(state["content"].encode()).hexdigest() + "  " + canonical
        return SimpleNamespace(data=SimpleNamespace(output=output))

    def write(*, file, content):
        assert file == canonical
        state["writes"].append(content)
        state["content"] = content

    def read(*, file):
        assert file == canonical
        return SimpleNamespace(data=SimpleNamespace(content=state["content"]))

    sandbox = AioSandbox.__new__(AioSandbox)
    sandbox._id = "aio-version-fix-test"
    sandbox._lock = threading.Lock()
    sandbox._client = SimpleNamespace(shell=SimpleNamespace(exec_command=execute), file=SimpleNamespace(write_file=write, read_file=read))
    runtime = SimpleNamespace(state={}, context={}, config={})

    async def initialize(runtime):
        return sandbox

    monkeypatch.setattr(tools, "ensure_sandbox_initialized_async", initialize)
    monkeypatch.setattr(tools, "ensure_sandbox_initialized", lambda runtime: sandbox)
    monkeypatch.setattr(tools, "ensure_thread_directories_exist", lambda runtime: None)
    monkeypatch.setattr(tools, "is_local_sandbox", lambda runtime: False)
    return sandbox, runtime, state, canonical


async def approved_write(runtime, path, binding, content):
    guard = binding["file_guard"]
    token = approved_file_versions.set({(guard["sandbox_id"], guard["path"]): binding["resource_version"]})
    try:
        return await tools.write_file_tool.coroutine(runtime, "Save approved content", path, content)
    finally:
        approved_file_versions.reset(token)


@pytest.mark.parametrize("alias", ["/mnt/user-data/outputs/./file.txt", "/mnt//user-data/outputs//file.txt", "/mnt/user-data/output-link/file.txt"])
def test_aio_aliases_share_one_binding_and_write_lock(aio_file, monkeypatch, alias):
    sandbox, runtime, state, canonical = aio_file

    async def run():
        bindings = [await tools.file_approval_binding(runtime, path) for path in [canonical, alias]]
        assert bindings[0] == bindings[1]
        version = sandbox.file_version

        def scheduling_window(path):
            observed = version(path)
            time.sleep(0.05)  # Schedule the other writer between check and write.
            return observed

        monkeypatch.setattr(sandbox, "file_version", scheduling_window)
        results = await asyncio.gather(approved_write(runtime, canonical, bindings[0], "first"), approved_write(runtime, alias, bindings[1], "second"))
        assert results.count("OK") == 1
        blocked = next(result for result in results if result != "OK")
        assert json.loads(blocked)["effect_status"] == "not_started"
        assert len(state["writes"]) == 1

    asyncio.run(run())


def test_aio_replace_uses_the_same_canonical_target_and_version(aio_file):
    sandbox, runtime, state, canonical = aio_file

    async def run():
        alias = "/mnt/user-data/outputs/./file.txt"
        binding = await tools.file_approval_binding(runtime, alias)
        guard = binding["file_guard"]
        assert guard["path"] == canonical
        token = approved_file_versions.set({(guard["sandbox_id"], guard["path"]): binding["resource_version"]})
        try:
            assert await tools.str_replace_tool.coroutine(runtime, "Edit approved content", alias, "original", "changed") == "OK"
            result = await tools.write_file_tool.coroutine(runtime, "Save older approved content", canonical, "stale")
            assert json.loads(result)["error_code"] == "resource_version_changed"
        finally:
            approved_file_versions.reset(token)
        assert state["writes"] == ["changed"]

    asyncio.run(run())


def test_aio_original_dotdot_is_resolved_by_provider_without_scope_rewrite(aio_file):
    sandbox, runtime, state, canonical = aio_file
    path = "/mnt/user-data/outputs/subdir/../file.txt"
    binding = asyncio.run(tools.file_approval_binding(runtime, path))
    assert state["canonical_requests"] == [path]
    assert binding["file_guard"]["path"] == canonical


@pytest.mark.parametrize("failure", ["symlink", "bad_response"])
def test_aio_unverifiable_paths_never_write(aio_file, failure):
    sandbox, runtime, state, canonical = aio_file
    state[failure] = True
    with pytest.raises(PermissionError if failure == "symlink" else OSError):
        asyncio.run(tools.file_approval_binding(runtime, canonical))
    token = approved_file_versions.set({(sandbox.id, canonical): hashlib.sha256(state["content"].encode()).hexdigest()})
    try:
        result = asyncio.run(tools.write_file_tool.coroutine(runtime, "Save", canonical, "new"))
    finally:
        approved_file_versions.reset(token)
    assert result.startswith("Error:")
    assert state["writes"] == []


def test_aio_legacy_symlink_write_retains_policy_but_ndt_binding_rejects(aio_file):
    sandbox, runtime, state, canonical = aio_file
    link = "/mnt/user-data/outputs/file-link.txt"
    state["symlink"] = True
    assert approved_file_versions.get() is None
    assert asyncio.run(tools.write_file_tool.coroutine(runtime, "Legacy symlink write", link, "legacy")) == "OK"
    assert state["writes"] == ["legacy"]
    with pytest.raises(PermissionError):
        asyncio.run(tools.file_approval_binding(runtime, link))


def test_aio_shell_preserves_filename_as_one_argument(aio_file):
    sandbox, runtime, state, canonical = aio_file
    filename = "/mnt/user-data/outputs/name' ; $(touch unexpected).txt"
    assert sandbox.file_operation_path(filename) == filename
    assert state["canonical_requests"] == [filename]
