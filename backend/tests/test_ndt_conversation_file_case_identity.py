"""Case aliases must not create two independent Windows file effects."""

import asyncio
import json
import os
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest
from langchain_core.messages import ToolMessage
from test_ndt_conversation_output_identity import execution, scope
from test_ndt_conversation_output_identity import local_files as local_files
from test_ndt_phase_approvals import setup

from app.ndt import conversation_files as files
from app.ndt.approvals import digest
from app.ndt.task_outputs import task_conversation_outputs


@pytest.mark.skipif(os.name != "nt", reason="Windows case-insensitive local file identity")
def test_case_aliases_cannot_both_create_the_same_conversation_output(local_files, monkeypatch, tmp_path):
    probe = tmp_path / "case-probe"
    probe.write_text("probe", encoding="utf-8")
    if not probe.with_name("CASE-PROBE").exists():
        pytest.skip("The temporary directory has case-sensitive Windows semantics")
    paths, control = local_files
    bindings = [files.conversation_file_binding(**scope(control), filename=name) for name in ("Foo.md", "foo.md")]
    assert all(binding["resource_version"] == "absent" for binding in bindings)
    first_checked, second_checked, first_finished = threading.Event(), threading.Event(), threading.Event()
    counter_lock, checks = threading.Lock(), 0
    original_check = files.check_approved_file_version

    def coordinated_check(*args, **kwargs):
        nonlocal checks
        original_check(*args, **kwargs)
        with counter_lock:
            checks += 1
            order = checks
        if order == 1:
            first_checked.set()
            # A shared lock prevents the second check until the first commit.
            # Distinct alias locks allow both absent checks to pass.
            second_checked.wait(0.3)
        else:
            second_checked.set()
            assert first_finished.wait(3)

    monkeypatch.setattr(files, "check_approved_file_version", coordinated_check)

    def write(index):
        try:
            binding = bindings[index]
            with execution(control, binding, f"create-{index}") as (runtime, _):
                response = files.write_conversation_file.func(runtime, binding["conversation_output"]["filename"], f"content-{index}")
            return json.loads(response) if isinstance(response, str) else response
        finally:
            if index == 0:
                first_finished.set()

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(write, 0)
        assert first_checked.wait(3)
        second = pool.submit(write, 1)
        results = [first.result(timeout=5), second.result(timeout=5)]
    assert sum(result.get("status") == "succeeded" for result in results) == 1
    assert results[1]["effect_status"] == "not_started"
    outputs = list(paths.sandbox_outputs_dir(control.store.thread_id, user_id=control.store.owner).iterdir())
    assert len(outputs) == 1 and outputs[0].read_text(encoding="utf-8") == "content-0"


@pytest.mark.skipif(os.name != "nt", reason="Windows case-insensitive local file identity")
def test_owned_case_alias_reuses_durable_output_and_revision_chain(local_files, tmp_path):
    _, control = local_files

    async def run():
        engine, store, _ = await setup(tmp_path)
        control.store = store
        try:
            outputs, original_ref, original_guard = [], None, None
            for index, (name, phase, by_ref) in enumerate([
                ("Foo.md", "a" * 32, False), ("foo.MD", "a" * 32, False), ("FOO.md", "b" * 32, True),
            ]):
                binding = files.conversation_file_binding(**scope(control, phase), filename=name, outputs=outputs,
                    output_ref=original_ref if by_ref else None)
                assert binding["output_owned"] is (index > 0)
                if index == 0:
                    original_ref = binding["conversation_output"]["output_ref"]
                    original_guard = binding["file_guard"]
                assert binding["conversation_output"]["output_ref"] == original_ref
                assert binding["file_guard"] == original_guard
                with execution(control, binding, f"write-{index}") as (runtime, call_id):
                    result = files.write_conversation_file.func(runtime, name, f"revision-{index}",
                        output_ref=original_ref if by_ref else None)
                assert result["status"] == "succeeded"
                message = ToolMessage(content=json.dumps(result), name="write_conversation_file", tool_call_id=f"write-{index}")
                await store.record_call(call_id, phase_id=phase, tool_name="write_conversation_file",
                    arguments_hash=digest([name, index]), state="completed", response=message.model_dump(mode="json"))
                outputs = await task_conversation_outputs(store)
                assert len(outputs) == 1 and outputs[0]["output_ref"] == original_ref
                assert outputs[0]["content_hash"] == result["conversation_output"]["content_hash"]
            assert outputs[0]["creator_phase_id"] == "a" * 32 and outputs[0]["writer_phase_id"] == "b" * 32
        finally:
            await engine.dispose()
    asyncio.run(run())
