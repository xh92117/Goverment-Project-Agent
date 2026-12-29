"""Real filesystem regression for scoped output storage at deep Windows paths."""

import hashlib
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from deerflow.tools.scoped_tool_outputs import ScopedToolOutputs


def scoped(root, **overrides):
    scope = {"user_id": "owner", "thread_id": "thread", "run_id": "run", "phase_id": "worker"}
    scope.update(overrides)
    return ScopedToolOutputs(scope=scope, storage_root=root), SimpleNamespace(context=scope)


def deep_root(tmp_path):
    root = tmp_path / "private"
    while len(str(root)) < 177:
        root /= "x" * max(1, min(50, 177 - len(str(root)) - 1))
    assert len(str(root / ("a" * 64) / ("b" * 32 + ".txt"))) > 260
    return root


def test_deep_storage_preserves_exact_body_after_reopen_and_preview(tmp_path):
    root = deep_root(tmp_path)
    store, runtime = scoped(root)
    content = "  原文\r\n" + "正文" * 6000 + "\r\n结尾  "
    ref = store.save(content, tool_name="stage_progress", outcome="submitted", runtime=runtime)
    store.register_preview(ref["output_id"], "c" * 64)
    reopened, _ = scoped(root)
    assert reopened.has_preview(ref["output_id"], "c" * 64)
    assert not reopened.has_preview(ref["output_id"], "d" * 64)
    pages, offset = [], 0
    while True:
        page = reopened.read(ref["output_id"], ref["sha256"], offset, 4000, runtime=runtime)
        pages.append(page["content"])
        if page["next_offset"] is None:
            break
        offset = page["next_offset"]
    assert "".join(pages) == content
    assert ref["sha256"] == hashlib.sha256(content.encode("utf-8")).hexdigest()
    assert reopened.directory.name == store.scope_hash
    assert set(path.name for path in reopened.directory.iterdir()) == {
        ref["output_id"] + suffix for suffix in (".txt", ".json", ".preview")
    }


def test_deep_storage_keeps_owner_hash_and_tamper_guards(tmp_path):
    root = deep_root(tmp_path)
    store, runtime = scoped(root)
    ref = store.save("private original", tool_name="stage_progress", outcome="submitted", runtime=runtime)
    other, other_runtime = scoped(root, user_id="other")
    with pytest.raises(PermissionError):
        store.read(ref["output_id"], ref["sha256"], 0, 100, runtime=other_runtime)
    with pytest.raises(FileNotFoundError):
        other.read(ref["output_id"], ref["sha256"], 0, 100, runtime=other_runtime)
    with pytest.raises(ValueError, match="hash"):
        store.read(ref["output_id"], "0" * 64, 0, 100, runtime=runtime)
    (store.directory / (ref["output_id"] + ".txt")).write_text("tampered", encoding="utf-8")
    with pytest.raises(ValueError, match="changed"):
        store.read(ref["output_id"], ref["sha256"], 0, 100, runtime=runtime)


@pytest.mark.parametrize("replacement", ["root", "scope", "content", "metadata", "preview"])
def test_storage_rejects_real_symlink_substitution(tmp_path, replacement):
    root = tmp_path / "private"
    store, runtime = scoped(root)
    ref = store.save("immutable", tool_name="stage_progress", outcome="submitted", runtime=runtime)
    store.register_preview(ref["output_id"], "c" * 64)
    original = {"root": root, "scope": store.directory,
                "content": store.directory / (ref["output_id"] + ".txt"),
                "metadata": store.directory / (ref["output_id"] + ".json"),
                "preview": store.directory / (ref["output_id"] + ".preview")}[replacement]
    target = tmp_path / "substituted"
    is_directory = original.is_dir()
    original.rename(target)
    # This intentionally has no Windows skip: the local regression must exercise
    # an actual filesystem redirect, rather than patch Path.resolve.
    original.symlink_to(target, target_is_directory=is_directory)
    if replacement == "preview":
        assert not store.has_preview(ref["output_id"], "c" * 64)
    else:
        with pytest.raises(PermissionError, match="path has changed"):
            store.read(ref["output_id"], ref["sha256"], 0, 100, runtime=runtime)
    if replacement in {"root", "scope"}:
        with pytest.raises(PermissionError, match="path has changed"):
            store.save("new content", tool_name="stage_progress", outcome="submitted", runtime=runtime)


@pytest.mark.skipif(os.name != "nt", reason="Windows extended path syntax")
def test_existing_extended_root_and_plain_root_reopen_same_bytes(tmp_path):
    root = deep_root(tmp_path)
    extended = Path("\\\\?\\" + str(root.absolute()))
    store, runtime = scoped(extended)
    ref = store.save("existing layout", tool_name="stage_progress", outcome="submitted", runtime=runtime)
    plain, _ = scoped(root)
    assert plain.scope_hash == store.scope_hash
    assert plain.read(ref["output_id"], ref["sha256"], 0, 100, runtime=runtime)["content"] == "existing layout"
    assert str(store.directory).count("\\\\?\\") == 1


@pytest.mark.skipif(os.name != "nt", reason="Windows UNC path syntax")
@pytest.mark.parametrize("root", [r"\\server\share\private", r"\\?\UNC\server\share\private"])
def test_unc_paths_keep_server_share_and_existing_prefix(root):
    # Constructor-only: do not contact an invented server or claim SMB I/O coverage.
    store, _ = scoped(Path(root))
    assert store.directory == Path(r"\\?\UNC\server\share\private") / store.scope_hash


@pytest.mark.skipif(os.name != "nt", reason="Windows drive path syntax")
def test_relative_root_remains_absolute_without_changing_layout(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    store, runtime = scoped(Path("private"))
    ref = store.save("relative root", tool_name="stage_progress", outcome="submitted", runtime=runtime)
    assert store.directory.is_absolute()
    assert (tmp_path / "private" / store.scope_hash / (ref["output_id"] + ".txt")).read_text(encoding="utf-8") == "relative root"


@pytest.mark.asyncio
async def test_result_reference_saves_and_restores_deep_body_with_real_receipt(tmp_path):
    from test_ndt_phase_approvals import setup
    from test_ndt_result_refs import complete_submission, read_all

    from app.ndt.result_refs import ResultReferences

    engine, store, control = await setup(tmp_path)
    try:
        child = await control.child(key="deep-output", assignment="Produce an assigned result", tools=["stage_progress"])
        binding = {"version": 1, "contract_revision": 1, "attempt_id": "server-attempt", "goal_ids": ["goal"]}
        root = deep_root(tmp_path)
        refs = ResultReferences(control, lambda phase: binding, storage_root=root)
        body = "  原文\r\n" + "exact result\n" * 1000
        ref = await complete_submission(refs, store, child, body)
        assert await read_all(refs, ref) == body
        await refs.accept(ref.ref_id, ref.content_hash, decision="accepted", note="Full original matches the assigned outcome")
        snapshot = await store.snapshot()
        engine2, _, recovered = await setup(tmp_path, saved=snapshot["runtime"])
        try:
            reopened = ResultReferences(recovered, lambda phase: binding, storage_root=root)
            assert await reopened.resolve_accepted(ref.ref_id, ref.content_hash) == body
        finally:
            await engine2.dispose()
    finally:
        await engine.dispose()
