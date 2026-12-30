import asyncio
import hashlib
import importlib
import sys
from types import SimpleNamespace

from app.ndt import worker_runner
import pytest
from langchain_core.messages import AIMessage

from app.ndt import agent, conversation_files, experts, integrations
from deerflow.config.paths import Paths
from deerflow.runtime.user_context import require_current_user
from test_lead_agent_model_resolution import _make_app_config, _make_model
from test_ndt_review_20260917 import CaptureModel
from test_ndt_stage4 import gateway as gateway
from test_ndt_stage7 import ndt as ndt


def test_local_temporary_catalog_has_only_scoped_text_tools():
    cfg = _make_app_config([_make_model("test", supports_thinking=False)])
    assert integrations.temporary_tools(cfg) == {}
    catalog = integrations.temporary_tools(cfg, conversation_files=True)
    assert {"read_conversation_file", "write_conversation_file"} <= set(catalog)
    assert "bash" not in catalog and "read_file" not in catalog


def test_conversation_text_files_are_bounded_and_thread_scoped(tmp_path, monkeypatch):
    paths = Paths(str(tmp_path))
    monkeypatch.setattr(conversation_files, "get_paths", lambda: paths)
    owner, thread = "owner-1", "thread-1"
    uploads = paths.sandbox_uploads_dir(thread, user_id=owner)
    uploads.mkdir(parents=True)
    (uploads / "data.csv").write_bytes(b"a,b\n1,2\n")
    digest = hashlib.sha256(b"a,b\n1,2\n").hexdigest()
    assert conversation_files._read_text(owner, thread, "data.csv", limit=4) == {
        "filename": "data.csv", "text": "a,b\n", "next_offset": 4, "content_hash": digest,
        "byte_size": 8, "total_chars": 8, "offset": 0, "end_offset": 4,
    }
    assert conversation_files._read_text(owner, thread, "data.csv", offset=4)["error_code"] == "version_required"
    assert conversation_files._read_text(owner, thread, "data.csv", offset=4, expected_hash=digest)["text"] == "1,2\n"
    with pytest.raises(FileNotFoundError):
        conversation_files._read_text(owner, "other-thread", "data.csv")
    with pytest.raises(ValueError):
        conversation_files._read_text(owner, thread, "../data.csv")
    with pytest.raises(ValueError):
        conversation_files._read_text(owner, thread, "data.csv:secret")
    with pytest.raises(ValueError):
        conversation_files._read_text(owner, thread, "data.csv", limit=20001)
    task_id = "a" * 32
    result = conversation_files._write_text(owner, thread, task_id, "answer.md", "# Answer")
    assert result == f"/mnt/user-data/outputs/{task_id}-answer.md"
    assert (paths.sandbox_outputs_dir(thread, user_id=owner) / f"{task_id}-answer.md").read_text(encoding="utf-8") == "# Answer"
    with pytest.raises(ValueError):
        conversation_files._write_text(owner, thread, task_id, "../answer.md", "bad")
    with pytest.raises(ValueError):
        conversation_files._write_text(owner, thread, task_id, "huge.md", "x" * (conversation_files.MAX_WRITE_BYTES + 1))
    other = paths.sandbox_uploads_dir("other-thread", user_id=owner)
    other.mkdir(parents=True)
    link = other / "linked.csv"
    try:
        link.symlink_to(uploads / "data.csv")
    except OSError:
        pass  # Windows users without symlink privilege still exercise the scope check above.
    else:
        with pytest.raises(PermissionError):
            conversation_files._read_text(owner, "other-thread", "linked.csv")


def test_replacing_an_upload_only_publishes_complete_bytes_and_pins_unicode_pages(tmp_path, monkeypatch):
    from deerflow.uploads.manager import atomic_upload_file

    paths = Paths(str(tmp_path))
    monkeypatch.setattr(conversation_files, "get_paths", lambda: paths)
    directory = paths.sandbox_uploads_dir("thread", user_id="owner")
    directory.mkdir(parents=True)
    name = "清单.txt"
    def read(**kwargs):
        return conversation_files._read_text("owner", "thread", name, **kwargs)
    (directory / name).write_bytes("甲🌱\nA".encode("utf-8-sig"))
    first = read(limit=2)
    follow = {"offset": first["next_offset"], "expected_hash": first["content_hash"]}
    with pytest.raises(RuntimeError, match="cancelled"):
        with atomic_upload_file(directory, name) as (_, stream):
            stream.write("乙".encode())
            stream.flush()
            assert first["text"] + read(**follow)["text"] == "甲🌱\nA"
            raise RuntimeError("cancelled")
    assert read(**follow)["text"] == "\nA"
    with atomic_upload_file(directory, name) as (_, stream):
        stream.write("乙🌱\nB".encode("utf-8-sig"))
    stale = read(**follow)
    assert stale["error_code"] == "stale_version" and "text" not in stale
    assert read()["text"] == "乙🌱\nB"
    (directory / name).unlink()
    assert read(**follow)["error_code"] == "stale_version"


def test_conversation_file_tool_rejects_missing_or_wrong_worker_scope(monkeypatch):
    monkeypatch.setattr(conversation_files, "resolve_runtime_user_id", lambda runtime: "owner-1")
    with pytest.raises(PermissionError):
        conversation_files._scope(SimpleNamespace(context={"thread_id": "t", "user_id": "owner-1"}))
    with pytest.raises(PermissionError):
        conversation_files._scope(SimpleNamespace(context={"thread_id": "t", "user_id": "owner-2", "ndt_task_id": "a" * 32}))


def test_temporary_worker_reads_and_writes_standalone_text(ndt, monkeypatch):
    monkeypatch.delitem(sys.modules, "deerflow.subagents.executor", raising=False)
    executor = importlib.import_module("deerflow.subagents.executor")

    for name in ("SubagentExecutor", "SubagentStatus", "cleanup_background_task", "get_background_task_result", "request_cancel_background_task"):
        monkeypatch.setattr(worker_runner, name, getattr(executor, name))
    owner = str(require_current_user().id)
    thread_id = "text-worker"
    uploads = conversation_files.get_paths().sandbox_uploads_dir(thread_id, user_id=owner)
    uploads.mkdir(parents=True, exist_ok=True)
    (uploads / "input.csv").write_bytes(b"value\n42\n")
    model = CaptureModel(responses=[
        AIMessage(content="", tool_calls=[{"name": "read_conversation_file", "args": {"filename": "input.csv"}, "id": "read-file"}]),
        AIMessage(content="", tool_calls=[{"name": "write_conversation_file", "args": {"filename": "answer.md", "content": "# 42"}, "id": "write-file"}]),
        AIMessage(content="已生成文件"),
    ])
    monkeypatch.setattr(executor, "create_chat_model", lambda **kwargs: model)
    cfg = _make_app_config([_make_model("test", supports_thinking=False)])
    delegate = experts.make_delegate(None, prompts={}, app_config=cfg, model_name="test", middleware=agent.NdtScopeMiddleware, owner=owner, thread_id=thread_id)
    result = asyncio.run(delegate("temporary", "处理 input.csv", role="文本处理", tool_names=("read_conversation_file", "write_conversation_file")))
    assert result["execution_status"] == "completed"
    assert result["delegation_receipt"]["execution_status"] == "completed"
    assert result["delegation_receipt"]["tool_results"]["by_name"] == {
        "read_conversation_file": 1, "write_conversation_file": 1,
    }
    outputs = conversation_files.get_paths().sandbox_outputs_dir(thread_id, user_id=owner)
    assert len(list(outputs.glob("*-answer.md"))) == 1
    assert list(outputs.glob("*-answer.md"))[0].read_text(encoding="utf-8") == "# 42"
