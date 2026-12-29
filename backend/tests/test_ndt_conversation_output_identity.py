"""Native file identity/version receipts, without model calls or human grants."""

import asyncio
import hashlib
import json
import os
from contextlib import contextmanager
from copy import deepcopy
from types import SimpleNamespace

import pytest
from langchain_core.messages import ToolMessage
from test_ndt_phase_approvals import setup

from app.ndt import conversation_files as files
from app.ndt.approvals import current_approval_runtime, current_tool_execution_id, digest
from deerflow.config.paths import Paths
from deerflow.runtime.user_context import require_current_user
from deerflow.sandbox.file_versions import FileVersionConflict, approved_file_versions


@pytest.fixture
def local_files(tmp_path, monkeypatch):
    paths = Paths(str(tmp_path / "files"))
    monkeypatch.setattr(files, "get_paths", lambda: paths)
    store = SimpleNamespace(owner=str(require_current_user().id), thread_id="thread", project_id="", run_id="run")
    control = SimpleNamespace(store=store, state={"task_policy": {"protocol_version": 1}})
    return paths, control


def scope(control, phase="a" * 32):
    store = control.store
    return dict(owner=store.owner, thread_id=store.thread_id, project_id=store.project_id, run_id=store.run_id, phase_id=phase)


@contextmanager
def execution(control, binding, tool_call_id):
    phase = binding["conversation_output"]["writer_phase_id"]
    actual_id = digest([control.store.run_id, phase, tool_call_id])
    tokens = [(current_approval_runtime, current_approval_runtime.set(control)),
              (current_tool_execution_id, current_tool_execution_id.set(actual_id)),
              (files.conversation_file_access, files.conversation_file_access.set(binding)),
              (approved_file_versions, approved_file_versions.set({("conversation", binding["file_guard"]["path"]): binding["resource_version"]}))]
    runtime = SimpleNamespace(context={"user_id": control.store.owner, "thread_id": control.store.thread_id, "ndt_task_id": phase}, config={})
    try:
        yield runtime, actual_id
    finally:
        for variable, token in reversed(tokens):
            variable.reset(token)


def write(control, *, phase="a" * 32, outputs=(), output_ref=None, text="first", call="first"):
    binding = files.conversation_file_binding(**scope(control, phase), filename="note.md", outputs=outputs, output_ref=output_ref)
    with execution(control, binding, call) as (runtime, call_id):
        result = files.write_conversation_file.func(runtime, "note.md", text, output_ref=output_ref)
    receipt = {"call_id": call_id, "phase_id": phase, "tool_name": "write_conversation_file", "arguments_hash": digest([text]),
               "state": "completed", "response": ToolMessage(content=json.dumps(result), name="write_conversation_file", tool_call_id=call).model_dump(mode="json")}
    return binding, result, receipt


def proof(control, receipt):
    return files.conversation_output_from_receipt(receipt, **scope(control, receipt["phase_id"]), call_id=receipt["call_id"])


def test_create_two_revisions_and_selected_cross_worker_read_write(local_files):
    paths, control = local_files
    first_binding, first, receipt = write(control)
    owned = proof(control, receipt)
    assert owned and owned["before_version"] == "absent" and owned["created_in_task"]
    assert first_binding["output_owned"] is False
    second_binding, second, second_receipt = write(control, outputs=[owned], text="second", call="second")
    latest = proof(control, second_receipt)
    assert second_binding["output_owned"] is True
    assert latest["before_version"] == owned["after_version"]
    assert latest["creating_call_id"] == owned["creating_call_id"]
    phase = "b" * 32
    binding = files.conversation_file_binding(**scope(control, phase), output_ref=latest["output_ref"], outputs=[latest])
    with execution(control, binding, "read") as (runtime, _):
        read = files.read_conversation_file.func(runtime, output_ref=latest["output_ref"])
    assert read["text"] == "second" and read["content_hash"] == latest["after_version"]
    _, third, third_receipt = write(control, phase=phase, outputs=[latest], output_ref=latest["output_ref"], text="third", call="third")
    revised = proof(control, third_receipt)
    assert revised["writer_phase_id"] == phase and revised["creator_phase_id"] == "a" * 32
    assert revised["output_ref"] == owned["output_ref"]
    assert first["artifact_path"] == second["artifact_path"] == third["artifact_path"]
    directory = paths.sandbox_outputs_dir(control.store.thread_id, user_id=control.store.owner)
    assert [path.read_text() for path in directory.iterdir()] == ["third"]


@pytest.mark.parametrize("changed", ["owner", "thread_id", "project_id", "run_id"])
def test_handoff_rejects_other_scope_and_guessed_reference(local_files, changed):
    _, control = local_files
    _, _, receipt = write(control)
    owned = proof(control, receipt)
    other = scope(control, "b" * 32)
    other[changed] += "-other"
    with pytest.raises(PermissionError, match="scope mismatch"):
        files.conversation_file_binding(**other, outputs=[owned], output_ref=owned["output_ref"])
    with pytest.raises(PermissionError, match="not in this worker"):
        files.conversation_file_binding(**scope(control, "b" * 32), output_ref=owned["output_ref"])


def test_existing_file_has_no_creation_proof_and_external_change_is_not_overwritten(local_files):
    _, control = local_files
    binding, _, receipt = write(control)
    unowned = files.conversation_file_binding(**scope(control), filename="note.md")
    assert not unowned["output_owned"] and not unowned["conversation_output"]["created_in_task"]
    owned = proof(control, receipt)
    ready = files.conversation_file_binding(**scope(control), filename="note.md", outputs=[owned])
    path = files._output_path(control.store.owner, control.store.thread_id, "a" * 32, "note.md")
    path.write_text("external", encoding="utf-8")
    with execution(control, ready, "after-change") as (runtime, _):
        result = json.loads(files.write_conversation_file.func(runtime, "note.md", "overwrite"))
    assert result["effect_status"] == "not_started"
    assert path.read_text() == "external"
    with pytest.raises(FileVersionConflict):
        files.conversation_file_binding(**scope(control), filename="note.md", outputs=[owned])


@pytest.mark.parametrize("damage", ["unknown", "failed_payload", "error_message", "message_type", "missing_status", "wrong_tool", "wrong_call", "scope", "version", "artifact", "bool_protocol"])
def test_only_confirmed_native_receipt_produces_output_reference(local_files, damage):
    _, control = local_files
    _, _, receipt = write(control)
    bad = deepcopy(receipt)
    content = json.loads(bad["response"]["content"])
    if damage == "unknown":
        bad["state"] = "unknown"
    elif damage == "failed_payload":
        content["status"] = "failed"
    elif damage == "error_message":
        bad["response"]["status"] = "error"
    elif damage == "message_type":
        bad["response"]["type"] = "ai"
    elif damage == "missing_status":
        del bad["response"]["status"]
    elif damage == "wrong_tool":
        bad["tool_name"] = "remote_write_conversation_file"
    elif damage == "wrong_call":
        bad["response"]["tool_call_id"] = "forged"
    elif damage == "scope":
        content["conversation_output"]["run_id"] = "another-run"
    elif damage == "version":
        content["conversation_output"]["after_version"] = "0" * 64
    elif damage == "artifact":
        content["artifact_path"] = "/mnt/user-data/outputs/other.md"
    else:
        content["conversation_output"]["protocol_version"] = True
    bad["response"]["content"] = json.dumps(content)
    assert proof(control, bad) is None


def test_v1_runtime_context_cannot_forge_execution_binding(local_files):
    _, control = local_files
    binding = files.conversation_file_binding(**scope(control), filename="note.md")
    runtime = SimpleNamespace(context={"user_id": control.store.owner, "thread_id": control.store.thread_id,
        "ndt_task_id": "a" * 32, "conversation_file_access": binding}, config={})
    token = current_approval_runtime.set(control)
    try:
        with pytest.raises(PermissionError, match="server execution binding"):
            files.write_conversation_file.func(runtime, "note.md", "forged")
    finally:
        current_approval_runtime.reset(token)


def test_unknown_post_write_failure_does_not_emit_success_proof(local_files, monkeypatch):
    _, control = local_files
    atomic = files.atomic_upload_file

    @contextmanager
    def unknown_after_commit(*args):
        with atomic(*args) as stream:
            yield stream
        raise OSError("lost acknowledgement after commit")

    monkeypatch.setattr(files, "atomic_upload_file", unknown_after_commit)
    with pytest.raises(OSError, match="after commit"):
        write(control)
    binding = files.conversation_file_binding(**scope(control), filename="note.md")
    assert binding["resource_version"] == hashlib.sha256(b"first").hexdigest()
    assert not binding["output_owned"] and not binding["conversation_output"]["created_in_task"]


def test_output_binding_rejects_hard_link_replacement(local_files, tmp_path):
    _, control = local_files
    _, _, receipt = write(control)
    owned = proof(control, receipt)
    path = files._output_path(control.store.owner, control.store.thread_id, "a" * 32, "note.md")
    os.link(path, tmp_path / "other-link")
    with pytest.raises(PermissionError, match="one hard link"):
        files.conversation_file_binding(**scope(control), filename="note.md", outputs=[owned])


def test_real_sqlite_receipt_survives_reload_without_second_file_write(tmp_path, monkeypatch):
    async def run():
        monkeypatch.setattr(files, "get_paths", lambda: Paths(str(tmp_path / "files")))
        engine, store, control = await setup(tmp_path)
        try:
            _, result, receipt = write(control)
            await store.record_call(receipt["call_id"], phase_id=receipt["phase_id"], tool_name=receipt["tool_name"],
                arguments_hash=receipt["arguments_hash"], state="completed", response=receipt["response"])
            saved = {**await store.receipt(receipt["call_id"]), **{key: receipt[key] for key in ("call_id", "phase_id", "tool_name")}}
            recovered = proof(control, saved)
            assert recovered == result["conversation_output"]
            monkeypatch.setattr(files, "atomic_upload_file", lambda *_: pytest.fail("Reconstruction must not write"))
            assert files.conversation_file_binding(**scope(control), filename="note.md", outputs=[recovered])["output_owned"]
            await store.record_call(receipt["call_id"], phase_id=receipt["phase_id"], tool_name=receipt["tool_name"],
                arguments_hash=receipt["arguments_hash"], state="unknown", response=receipt["response"])
            unknown = {**await store.receipt(receipt["call_id"]), **{key: receipt[key] for key in ("call_id", "phase_id", "tool_name")}}
            assert proof(control, unknown) is None
        finally:
            await engine.dispose()

    asyncio.run(run())
