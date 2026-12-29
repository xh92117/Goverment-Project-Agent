import hashlib
import json
import os
from types import SimpleNamespace

import pytest
import pytest_asyncio
from langchain_core.messages import ToolMessage
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.ndt import conversation_files as files
from app.ndt.approval_store import ApprovalStore
from app.ndt.json_utils import canonical_json_hash as digest
from app.ndt.migrations import ensure_schema
from deerflow.config.paths import Paths
from deerflow.runtime.user_context import require_current_user
from deerflow.sandbox.file_versions import FileVersionConflict


@pytest.fixture
def material(tmp_path, monkeypatch):
    paths = Paths(str(tmp_path))
    monkeypatch.setattr(files, "get_paths", lambda: paths)
    owner, thread = str(require_current_user().id), "source-thread"
    directory = paths.sandbox_uploads_dir(thread, user_id=owner)
    directory.mkdir(parents=True)
    name, text = "material.txt", "甲🌿\nABC\n"
    raw = text.encode("utf-8-sig")
    path = directory / name
    path.write_bytes(raw)
    return {"owner": owner, "thread_id": thread, "path": path, "filename": name,
            "raw": raw, "text": text, "request_ref": {"message_id": "original-request", "sha256": digest("input")}}


def describe(material):
    return files.describe_conversation_inputs(owner=material["owner"], thread_id=material["thread_id"],
        request_ref=material["request_ref"], files=[{"filename": material["filename"],
            "path": "../other-owner/secret", "content_hash": "f" * 64, "size": 999999}])[0]


def read(material, source, **kwargs):
    return files.read_conversation_input(source, owner=material["owner"], thread_id=material["thread_id"], **kwargs)


def receipt(source, page, *, run_id="run", phase="a" * 32, original="read"):
    return {"state": "completed", "tool_name": "read_conversation_file", "phase_id": phase,
            "call_id": digest([run_id, phase, original]), "arguments_hash": digest([source["input_ref"], page["offset"]]),
            "response": ToolMessage(content=json.dumps(page, ensure_ascii=False), name="read_conversation_file",
                                    tool_call_id=original).model_dump(mode="json")}


def coverage(material, source, receipts, **kwargs):
    return files.conversation_input_coverage(source, receipts, owner=material["owner"],
        thread_id=material["thread_id"], project_id="", run_id="run", phase_ids={"a" * 32}, **kwargs)


def test_input_descriptor_comes_from_actual_scoped_bytes_without_body(material):
    source = describe(material)
    assert source["content_hash"] == hashlib.sha256(material["raw"]).hexdigest()
    assert source["byte_size"] == len(material["raw"])
    assert source["total_chars"] == len(material["text"])
    assert source["kind"] == "upload" and source["protocol_version"] == 1
    assert "text" not in source and "path" not in source
    assert source["request_ref"] == material["request_ref"]
    assert describe(material) == source
    assert files.conversation_input_binding(owner=material["owner"], thread_id=material["thread_id"],
        input_ref=source["input_ref"], inputs=[source]) == source


@pytest.mark.parametrize("field", ["owner", "thread_id", "input_ref", "content_hash", "filename", "request_ref"])
def test_descriptor_tampering_and_cross_scope_are_rejected(material, field):
    source = describe(material)
    source[field] = {"message_id": "other", "sha256": digest("other")} if field == "request_ref" else "other"
    with pytest.raises((ValueError, PermissionError)):
        read(material, source)


@pytest.mark.parametrize("change", ["replace", "delete"])
def test_fixed_input_version_never_silently_rebinds(material, change):
    source = describe(material)
    if change == "replace":
        material["path"].write_text("changed material", encoding="utf-8")
    else:
        material["path"].unlink()
    with pytest.raises(FileVersionConflict):
        read(material, source)
    with pytest.raises(FileVersionConflict):
        files.conversation_input_binding(owner=material["owner"], thread_id=material["thread_id"],
            input_ref=source["input_ref"], inputs=[source])


def test_real_unicode_pages_require_all_intervals_and_accept_duplicate_receipt(material):
    source = describe(material)
    first = read(material, source, limit=2)
    last = read(material, source, offset=5, limit=20)
    middle = read(material, source, offset=2, limit=3)
    assert first["text"] + middle["text"] + last["text"] == material["text"]
    assert [(x["offset"], x["end_offset"]) for x in (first, middle, last)] == [(0, 2), (2, 5), (5, 7)]
    rows = [receipt(source, first, original="first"), receipt(source, last, original="last")]
    partial = coverage(material, source, rows)
    assert partial["complete"] is False and partial["missing"] == [[2, 5]]
    rows += [receipt(source, middle, original="middle"), rows[0]]
    full = coverage(material, source, rows)
    assert full["complete"] is True and full["missing"] == []
    assert len(full["call_ids"]) == 3


@pytest.mark.parametrize("damage", ["ai", "failed", "started", "wrong_call", "wrong_phase", "wrong_tool",
                                   "body", "page_hash", "source_hash", "source_ref", "offset", "total", "foreign_owner"])
def test_coverage_rejects_untrusted_or_inconsistent_receipts(material, damage):
    source = describe(material)
    page = read(material, source)
    row = receipt(source, page)
    if damage == "ai":
        row["response"]["type"] = "ai"
    elif damage == "failed":
        row["response"]["status"] = "error"
    elif damage == "started":
        row["state"] = "started"
    elif damage == "wrong_call":
        row["response"]["tool_call_id"] = "unrelated"
    elif damage == "wrong_phase":
        row["phase_id"] = "b" * 32
    elif damage == "wrong_tool":
        row["tool_name"] = "web_fetch"
    else:
        if damage == "body":
            page["text"] += "forged"
        elif damage == "offset":
            page["offset"] = True
        elif damage == "total":
            page["total_chars"] += 1
        else:
            key = {"source_hash": "content_hash", "source_ref": "input_ref", "foreign_owner": "owner"}.get(damage, damage)
            page["conversation_input_read"][key] = "forged"
        row["response"]["content"] = json.dumps(page, ensure_ascii=False)
    assert coverage(material, source, [row])["complete"] is False


def test_empty_file_still_requires_one_real_successful_read(material):
    material["path"].write_bytes(b"")
    source = describe(material)
    assert coverage(material, source, [])["complete"] is False
    page = read(material, source)
    assert page["offset"] == page["end_offset"] == page["total_chars"] == 0
    assert coverage(material, source, [receipt(source, page)])["complete"] is True


@pytest.mark.parametrize("name", ["../escape.txt", "C:escape.txt", "bad\x00.txt"])
def test_current_message_filenames_cannot_supply_paths(material, name):
    with pytest.raises((ValueError, PermissionError)):
        files.describe_conversation_inputs(owner=material["owner"], thread_id=material["thread_id"],
            request_ref=material["request_ref"], files=[{"filename": name}])


@pytest_asyncio.fixture
async def store(material, tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'read-proof.db'}")
    await ensure_schema(engine)
    sf = async_sessionmaker(engine, expire_on_commit=False)
    value = ApprovalStore(sf, owner=material["owner"], thread_id=material["thread_id"], project_id="", run_id="run")
    try:
        yield value
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_real_sqlite_read_receipts_rebuild_coverage_and_do_not_cross_owner(material, store):
    source = describe(material)
    for offset in (0, 3, 6):
        row = receipt(source, read(material, source, offset=offset, limit=3), original=f"read-{offset}")
        await store.record_call(row["call_id"], **{k: row[k] for k in ("phase_id", "tool_name", "arguments_hash", "state", "response")})
    recreated = ApprovalStore(store.sf, owner=store.owner, thread_id=store.thread_id, project_id="", run_id="run")
    assert coverage(material, source, await recreated.effect_receipts())["complete"] is True
    for field in ("owner", "thread_id", "project_id", "run_id"):
        scope = dict(owner=store.owner, thread_id=store.thread_id, project_id="", run_id="run")
        scope[field] += "-foreign"
        foreign = ApprovalStore(store.sf, **scope)
        assert await foreign.effect_receipts() == []
        assert coverage(material, source, await foreign.effect_receipts())["complete"] is False


@pytest.mark.parametrize("kind", ["missing", "non_utf8", "binary", "too_large"])
def test_unavailable_catalog_keeps_supported_inputs_without_minting_missing_refs(material, kind):
    path = material["path"].with_name("unsupported.dat")
    if kind != "missing":
        path.write_bytes({"non_utf8": b"\xff", "binary": b"abc\x00def", "too_large": b"x" * (files.MAX_READ_BYTES + 1)}[kind])
    incoming = [{"filename": path.name}, {"filename": material["filename"]}]
    args = dict(owner=material["owner"], thread_id=material["thread_id"], request_ref=material["request_ref"], files=incoming)
    with pytest.raises((FileNotFoundError, files.ConversationInputUnavailable)):
        files.describe_conversation_inputs(**args)
    unavailable = []
    result = files.describe_conversation_inputs(**args, unavailable=unavailable)
    assert result == [describe(material)]
    assert unavailable == [{"filename": path.name, "reason": kind}]


def test_unavailable_catalog_never_downgrades_unsafe_paths_or_missing_scope(material):
    args = dict(owner=material["owner"], thread_id=material["thread_id"], request_ref=material["request_ref"], unavailable=[])
    with pytest.raises(ValueError):
        files.describe_conversation_inputs(**args, files=[{"filename": "../outside"}])
    linked = material["path"].with_name("hardlink.txt")
    os.link(material["path"], linked)
    with pytest.raises(PermissionError):
        files.describe_conversation_inputs(**args, files=[{"filename": linked.name}])
    for key, value in (("owner", ""), ("thread_id", ""), ("request_ref", {})):
        with pytest.raises((PermissionError, ValueError)):
            files.describe_conversation_inputs(**{**args, key: value}, files=[])
    assert args["unavailable"] == []


@pytest.mark.parametrize("mismatch", ["input_ref", "filename", "output_ref", "expected_hash"])
def test_existing_read_tool_requires_actual_server_input_binding(material, mismatch):
    source = describe(material)
    runtime = SimpleNamespace(context={"user_id": material["owner"], "thread_id": material["thread_id"], "ndt_task_id": "a" * 32}, config={})
    with pytest.raises(PermissionError, match="server execution binding"):
        files.read_conversation_file.func(runtime, input_ref=source["input_ref"])
    token = files.conversation_input_access.set(source)
    try:
        page = files.read_conversation_file.func(runtime, input_ref=source["input_ref"])
        assert page["text"] == material["text"]
        with pytest.raises((PermissionError, FileVersionConflict)):
            files.read_conversation_file.func(runtime, **{mismatch: "other"})
    finally:
        files.conversation_input_access.reset(token)


@pytest.mark.asyncio
async def test_long_unicode_input_coverage_survives_store_recreation_and_rejects_mixed_versions(material, store):
    text = "编号🌿\r\n" * 10001
    material["path"].write_bytes(text.encode("utf-8-sig"))
    source = describe(material)
    for index, offset in enumerate(range(0, len(text), 20000)):
        page = read(material, source, offset=offset)
        row = receipt(source, page, original=f"long-{index}")
        await store.record_call(row["call_id"], **{k: row[k] for k in ("phase_id", "tool_name", "arguments_hash", "state", "response")})
        if index == 0:
            assert not coverage(material, source, await store.effect_receipts())["complete"]
    rebuilt = ApprovalStore(store.sf, owner=store.owner, thread_id=store.thread_id, project_id="", run_id="run")
    rows = await rebuilt.effect_receipts()
    assert coverage(material, source, rows)["ranges"] == [[0, len(text)]]
    assert coverage(material, source, rows)["complete"]
    material["path"].write_bytes(text.replace("编号", "内容").encode("utf-8-sig"))
    with pytest.raises(FileVersionConflict):
        read(material, source, offset=20000)
    newer = describe(material)
    assert not coverage(material, newer, rows)["complete"]


def test_conflicting_duplicate_call_cannot_combine_separate_pages(material):
    source = describe(material)
    rows = [receipt(source, read(material, source, limit=3)), receipt(source, read(material, source, offset=3))]
    result = coverage(material, source, rows)
    assert result["complete"] is False and result["call_ids"] == []


@pytest.mark.asyncio
async def test_real_persisted_output_chain_can_be_selected_as_fixed_version_input(material, store):
    from test_ndt_conversation_output_identity import write
    from app.ndt.task_outputs import task_conversation_outputs

    control = SimpleNamespace(store=store, state={"task_policy": {"protocol_version": 1}})
    _, result, row = write(control, text="Saved source body")
    await store.record_call(row["call_id"], **{k: row[k] for k in ("phase_id", "tool_name", "arguments_hash", "state", "response")})
    rebuilt = ApprovalStore(store.sf, owner=store.owner, thread_id=store.thread_id, project_id="", run_id="run")
    outputs = await task_conversation_outputs(rebuilt)
    assert len(outputs) == 1 and outputs[0]["content_hash"] == result["conversation_output"]["content_hash"]
    source = files.describe_conversation_output(outputs[0], owner=store.owner, thread_id=store.thread_id,
        request_ref=material["request_ref"], project_id="", run_id="run")
    assert source["kind"] == "conversation_output" and "text" not in source
    assert read(material, source)["text"] == "Saved source body"
    with pytest.raises(PermissionError, match="coverage scope"):
        files.conversation_input_coverage(source, [], owner=store.owner, thread_id=store.thread_id,
            project_id="foreign", run_id=store.run_id, phase_ids=set())
    for key in ("owner", "thread_id", "project_id", "run_id"):
        args = dict(owner=store.owner, thread_id=store.thread_id, project_id="", run_id="run", request_ref=material["request_ref"])
        args[key] += "-foreign"
        with pytest.raises(PermissionError):
            files.describe_conversation_output(outputs[0], **args)
    write(control, text="Revised source body", outputs=outputs, call="revision")
    with pytest.raises(FileVersionConflict):
        read(material, source)
