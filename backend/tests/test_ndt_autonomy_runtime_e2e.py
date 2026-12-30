"""Isolated socket HTTP / SQLite recovery with scripted models, never providers.

The real Gateway lifespan, authentication, root graph, child executor, native
file tools and delivery journal run here. Model route/review choices are fixed;
these tests establish runtime invariants, not autonomous model quality.
"""

from __future__ import annotations

import asyncio
import hashlib
import importlib
import json
import os
import socket
import sqlite3
import sys
import threading
import time
import traceback
import uuid
from contextlib import contextmanager
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import httpx
from app.ndt import worker_runner
import pytest
import uvicorn
from _agent_e2e_helpers import FakeToolCallingModel
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from pydantic import Field
from test_runtime_lifecycle_e2e import (
    _preserve_process_config_singletons,
    _register_user,
    _reset_process_singletons,
    _wait_for_status,
    isolated_deer_flow_home as isolated_deer_flow_home,
)

pytestmark = pytest.mark.no_auto_user

BODY = "  Recovery fixture\nOne native file, one completed result.\n"
QUESTION = "把给定文本原样保存为 recovery.txt，并返回相同正文。给定文本：\n" + BODY


class _Model(FakeToolCallingModel):
    script: Any
    calls: int = 0
    tool_sets: list = Field(default_factory=list)

    def bind_tools(self, tools, **kwargs):
        self.tool_sets.append({tool.name if hasattr(tool, "name") else tool["name"] for tool in tools})
        return self

    def _generate(self, messages, *args, **kwargs):
        self.calls += 1
        assert self.calls <= 12, "The deterministic model unexpectedly looped"
        return ChatResult(generations=[ChatGeneration(message=self.script(messages))])


def _call(name, args, identity):
    return AIMessage(content="", tool_calls=[{"name": name, "args": args, "id": identity}])


class _Scenario:
    def __init__(self):
        self.child_entered = threading.Event()
        self.release_child = threading.Event()
        self.lead = _Model(responses=[], script=self.lead_reply)
        self.child = _Model(responses=[], script=self.child_reply)
        self.native_errors = []
        self.native_calls = 0
        self.native_entered = threading.Event()
        self.release_native = threading.Event()
        self.release_native.set()
        self.overwrite = False
        self.budget_boundary = False

    def lead_reply(self, messages):
        if "review_child_request" in self.lead.tool_sets[-1]:
            return _call("review_child_request", {"decision": "present", "summary": "本次申请范围已核对，保持原任务并交用户确认。"}, "approval-review")
        if self.overwrite:
            handoff = next((m for m in reversed(messages) if m.type == "tool" and m.name == "delegate_temporary"), None)
            if handoff:
                return _call("submit_delivery", {"kind": "general", "goal_results": [{
                    "goal_id": "g1", "status": "partial", "answer": "已按明确决定覆盖文件；原有文件不作为本任务新建成果。",
                    "source_call_ids": [handoff.tool_call_id],
                }]}, "review-partial")
        review = next((m for m in reversed(messages) if m.name == "result_review"), None)
        if review:
            item = json.loads(review.content.split("\n", 1)[1])[0]
            assert item["original_result"] == BODY
            return _call("submit_delivery", {"kind": "general", "goal_results": [{
                "goal_id": "g1", "status": "completed", "answer": "",
                "source_call_ids": [item["source_call_id"]], "result_ref": item["result_ref"],
                "review_note": "逐字核对原文与指定文件交付，文本和换行完整。",
            }]}, "review")
        assert any(m.name == "goal_intake" for m in messages), [m.name for m in messages]
        return _call("route_request", {"mode": "delegate", "goals": [{
            "role": "outcome", "outcome_basis": "需要保存并交付给定文本", "task": self.question,
            "need": "self_contained", "output": "answer", "operation": "compose",
            "delivery_target": {"kind": "conversation_file", "filename": "recovery.txt"},
        }]}, "route")

    def child_reply(self, messages):
        if self.child.calls == 1:
            self.child_entered.set()
            assert self.release_child.wait(30), "The test never released the child model"
            response = _call("write_conversation_file", {"filename": "recovery.txt", "content": BODY}, "native-write")
            if self.budget_boundary:
                response.tool_calls.append({"name": "write_conversation_file", "args": {"filename": "copy.txt", "content": BODY},
                                            "id": "native-copy", "type": "tool_call"})
                self.writes = {call["id"]: call["args"] for call in response.tool_calls}
            return response
        if self.budget_boundary and self.child.calls in {2, 3}:
            feedback = {m.tool_call_id: json.loads(m.content) for m in messages
                        if m.type == "tool" and m.name == "write_conversation_file"}
            if self.child.calls == 2:
                # Either parallel write can reserve the only available tool slot.
                assert feedback.keys() == self.writes.keys()
                pending, = [key for key, result in feedback.items() if result.get("reason") == "stage_report_required"]
                saved, = [key for key, result in feedback.items() if result.get("effect_status") == "confirmed"]
                assert saved != pending
                self.retry_write = self.writes[pending]
            else:
                assert feedback["copy-after-handoff-2"]["reason"] == "stage_report_required"
            return _call("write_conversation_file", self.retry_write, f"copy-after-handoff-{self.child.calls}")
        assert self.child.calls == (4 if self.budget_boundary else 2), "Unexpected extra native work"
        return _call("stage_progress", {"outcome": "partial" if self.overwrite else "complete", "summary": "已保存指定文件。",
            "result_body": BODY, "remaining": ["原有文件不应标为本任务新建成果。"] if self.overwrite else []}, "stage")

    @property
    def question(self):
        return QUESTION + ("\n另存一份相同的 copy.txt，仅创建这两份文件。" if self.budget_boundary else "")


@pytest.fixture
def runtime_env(isolated_deer_flow_home, tmp_path, monkeypatch):
    """Reuse lifecycle isolation; change only persistence required by this matrix."""
    _preserve_process_config_singletons(monkeypatch)
    _reset_process_singletons(monkeypatch)
    monkeypatch.setattr("app.ndt.configuration.validate_ndt_assets", lambda config, **kwargs: None)
    monkeypatch.setenv("NDT_AGENT_HOME", str(isolated_deer_flow_home))
    monkeypatch.setenv("AUTH_JWT_SECRET", "isolated-runtime-test-secret-" + "x" * 48)
    from app.gateway.auth import config as auth_config
    monkeypatch.setattr(auth_config, "_auth_config", None)
    from deerflow.config.app_config import get_app_config
    from deerflow.config.checkpointer_config import CheckpointerConfig, set_checkpointer_config
    cfg = get_app_config()
    cfg.database.sqlite_dir = str(isolated_deer_flow_home / "db")
    cfg.run_events.backend = "db"
    cfg.checkpointer = CheckpointerConfig(type="sqlite", connection_string=str(tmp_path / "checkpoints.db"))
    set_checkpointer_config(cfg.checkpointer)
    cfg.subagents.enabled = True
    cfg.subagents.approvals.enabled = True
    cfg.subagents.research.max_model_calls = 16
    # Some older tests replace this module with a stub. Use the real executor.
    from app.ndt import agent
    monkeypatch.delitem(sys.modules, "deerflow.subagents.executor", raising=False)
    executor = importlib.import_module("deerflow.subagents.executor")
    for name in ("SubagentExecutor", "SubagentStatus", "cleanup_background_task", "get_background_task_result", "request_cancel_background_task"):
        monkeypatch.setattr(worker_runner, name, getattr(executor, name))
    scenario = _Scenario()
    from app.ndt import conversation_files
    native_write = conversation_files._write_bound_text
    def observed_write(*args, **kwargs):
        scenario.native_calls += 1
        scenario.native_entered.set()
        assert scenario.release_native.wait(15), "The test never released the native operation"
        try:
            return native_write(*args, **kwargs)
        except Exception as exc:
            scenario.native_errors.append({"error": repr(exc), "filename": getattr(exc, "filename", None),
                                           "traceback": traceback.format_exc()})
            raise
    monkeypatch.setattr(conversation_files, "_write_bound_text", observed_write)
    monkeypatch.setattr(agent, "create_chat_model", lambda **_: scenario.lead)
    monkeypatch.setattr(executor, "create_chat_model", lambda **_: scenario.child)
    yield scenario, isolated_deer_flow_home
    scenario.release_child.set()
    scenario.release_native.set()


@contextmanager
def _server():
    """Real HTTP on a temporary listener; teardown drains only this test app."""
    from app.gateway.app import create_app
    app = create_app()
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    address = f"http://127.0.0.1:{listener.getsockname()[1]}"
    server = uvicorn.Server(uvicorn.Config(app, log_level="error", access_log=False, lifespan="on"))
    async def serve():
        app.state.test_loop = asyncio.get_running_loop()
        await server.serve(sockets=[listener])
    thread = threading.Thread(target=lambda: asyncio.run(serve()), daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 20
        while not server.started and thread.is_alive() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert server.started, "Isolated Gateway startup failed"
        with httpx.Client(base_url=address, timeout=30) as client:
            yield client, app
    finally:
        server.should_exit = True
        thread.join(20)
        listener.close()
        assert not thread.is_alive(), "Isolated Gateway did not drain"


def _body():
    return {"assistant_id": "ndt", "on_disconnect": "continue", "stream_mode": ["values"],
            "input": {"messages": [{"role": "user", "content": QUESTION}]},
            "context": {"project_id": "", "ndt_mode": "general", "ndt_web_search_enabled": False,
                        "ndt_auto_approve_tools": True, "model_name": "fake-test-model"}}


def _thread(client, csrf):
    thread_id = str(uuid.uuid4())
    response = client.post("/api/threads", json={"thread_id": thread_id,
        "metadata": {"source": "ndt-workbench", "project_id": "", "ndt_mode": "general"}},
        headers={"X-CSRF-Token": csrf})
    assert response.status_code == 200, response.text
    return thread_id


def _delivery(client, thread_id, run_id, expected=BODY):
    response = client.get(f"/api/threads/{thread_id}/runs/{run_id}/delivery")
    assert response.status_code == 200, response.text
    packet = response.json()
    receipt, message = packet["ndt_delivery"], packet["message"]
    assert receipt["state"] == "persisted", packet
    assert packet["run_id"] == run_id
    text = message["content"]["content"]
    assert isinstance(text, str) and text.strip()
    if expected is not None:
        assert text == expected
    assert receipt["final_message_id"] == message["content"]["id"]
    assert receipt["final_message_seq"] == message["seq"]
    assert receipt["content_hash"] == hashlib.sha256(text.encode()).hexdigest()
    return packet


def _snapshot(home, run_id):
    # Read only this fixture's SQLite; do not route through production GET/reconcile.
    with sqlite3.connect((home / "data/test.db").as_uri() + "?mode=ro", uri=True) as conn:
        row = conn.execute("SELECT runtime_json FROM ndt_execution_snapshots WHERE run_id=?", (run_id,)).fetchone()
    assert row is not None
    return json.loads(row[0])


def _native_receipts(home, run_id):
    with sqlite3.connect((home / "data/test.db").as_uri() + "?mode=ro", uri=True) as conn:
        rows = conn.execute("SELECT call_id,phase_id,state,response_json FROM ndt_tool_executions "
            "WHERE run_id=? AND tool_name='write_conversation_file'", (run_id,)).fetchall()
    return [{"call_id": call, "phase_id": phase, "state": state, "response": json.loads(response) if response else None}
            for call, phase, state, response in rows]


def _on_server(app, coroutine):
    return asyncio.run_coroutine_threadsafe(coroutine, app.state.test_loop).result(10)


def _finish(client, app, thread_id, run_id, expected):
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        state = client.get(f"/api/threads/{thread_id}/runs/{run_id}").json()
        if state["status"] in {expected, "success", "error", "timeout", "interrupted", "waiting_approval"}:
            record = _on_server(app, app.state.run_manager.get(run_id))
            assert state["status"] == expected, (state["status"], record.error)
            return state
        time.sleep(0.02)
    raise AssertionError("Isolated run did not settle")


def _physical(path):
    # Independent physical check; do not change application guard/lock identity.
    return Path("\\\\?\\" + str(path.resolve())) if os.name == "nt" else path


def _artifact(client, thread_id):
    response = client.get(f"/api/threads/{thread_id}/artifacts")
    assert response.status_code == 200, response.text
    listing = response.json()
    assert listing["total"] == len(listing["artifacts"]) == 1, listing
    item = listing["artifacts"][0]
    downloaded = client.get(item["download_url"])
    assert downloaded.status_code == 200 and downloaded.content == BODY.encode(), downloaded.text
    assert item["size"] == len(downloaded.content)
    return item


async def _legacy_run(app, thread_id, owner):
    from app.gateway.deps import get_local_provider
    from deerflow.runtime import RunManager, RunStatus
    from deerflow.runtime.user_context import reset_current_user, set_current_user
    user = await get_local_provider().get_user(owner)
    assert user is not None
    token = set_current_user(user)
    try:
        manager = RunManager(store=app.state.run_store)  # pre-v1 historical producer
        record = await manager.create(thread_id, "ndt", user_id=owner)
        await app.state.run_event_store.put(thread_id=thread_id, run_id=record.run_id,
            event_type="llm.ai.response", category="message", content=AIMessage(content="Historical text", id="legacy-ai").model_dump(mode="json"))
        await manager.set_status(record.run_id, RunStatus.success)
        return record.run_id
    finally:
        reset_current_user(token)


def test_socket_disconnect_then_service_restart_preserves_same_delivery_and_native_file(runtime_env):
    scenario, home = runtime_env
    with _server() as (client, app):
        csrf = _register_user(client)
        thread_id = _thread(client, csrf)
        with client.stream("POST", f"/api/threads/{thread_id}/runs/stream", json=_body(),
                           headers={"X-CSRF-Token": csrf}) as stream:
            assert stream.status_code == 200, stream.read().decode()
            run_id = stream.headers["content-location"].rsplit("/", 1)[-1]
            received = []
            for line in stream.iter_lines():
                received.append(line)
                if line.startswith("data:"):
                    break
            assert scenario.child_entered.wait(10), "The actual child executor did not start"
        # The network response is closed before the child writes or final SSE exists.
        assert not any("event: end" in line for line in received)
        delayed_until = time.monotonic() + 15.1
        while time.monotonic() < delayed_until:
            pending = client.get(f"/api/threads/{thread_id}/runs/{run_id}/delivery")
            assert pending.status_code == 200 and pending.json()["ndt_delivery"]["state"] == "pending"
            assert pending.json()["message"] is None
            time.sleep(min(3, max(0, delayed_until - time.monotonic())))
        scenario.release_child.set()
        try:
            _wait_for_status(client, thread_id, run_id, "success", timeout=10)
        except AssertionError as exc:
            raise AssertionError(scenario.native_errors) from exc
        before = _delivery(client, thread_id, run_id)
        first_manager = app.state.run_manager
        cookies = dict(client.cookies)
        files = [_physical(path) for path in home.rglob("*recovery.txt")]
        assert len(files) == 1 and files[0].read_bytes() == BODY.encode()
        stamp = files[0].stat().st_mtime_ns
        count = (scenario.lead.calls, scenario.child.calls)
        assert count == (2, 2)
        assert scenario.native_calls == 1 and not scenario.native_errors
        saved = _snapshot(home, run_id)
        assert len(saved["children"]) == len(saved["result_refs"]["accepted"]) == 1
        receipts = _native_receipts(home, run_id)
        assert len(receipts) == 1 and receipts[0]["state"] == "completed"
        proof = json.loads(receipts[0]["response"]["content"])["conversation_output"]
        assert proof["before_version"] == "absent" and proof["after_version"] == before["ndt_delivery"]["content_hash"]
        assert proof["run_id"] == run_id and receipts[0]["phase_id"] in saved["children"]
        assert client.get(f"/api/threads/{thread_id}/runs/{run_id}/approvals").json()["approvals"] == []
        assert all("write_conversation_file" not in names for names in scenario.lead.tool_sets)
        artifact = _artifact(client, thread_id)
        owner = client.get("/api/v1/auth/me").json()["id"]
        legacy_id = _on_server(app, _legacy_run(app, thread_id, owner))
    with _server() as (client, app):
        assert app.state.run_manager is not first_manager
        client.cookies.update(cookies)
        assert _delivery(client, thread_id, run_id) == before
        assert _delivery(client, thread_id, run_id) == before
        assert (scenario.lead.calls, scenario.child.calls) == count
        assert scenario.native_calls == 1
        assert _native_receipts(home, run_id) == receipts
        assert files[0].read_bytes() == BODY.encode() and files[0].stat().st_mtime_ns == stamp
        assert _artifact(client, thread_id) == artifact
        legacy = client.get(f"/api/threads/{thread_id}/runs/{legacy_id}/delivery")
        assert legacy.status_code == 200 and legacy.json() == {"run_id": legacy_id, "ndt_delivery": None, "message": None}
        history = client.get(f"/api/threads/{thread_id}/runs/{legacy_id}/messages").json()["data"]
        assert any(row["content"].get("content") == "Historical text" for row in history)


def test_file_name_reply_persists_separately_from_downloaded_body(runtime_env, monkeypatch):
    scenario, _ = runtime_env
    monkeypatch.setitem(globals(), "QUESTION", "将下文原样存为 recovery.txt，聊天中只回复文件名。\n" + BODY)
    scenario.release_child.set()
    with _server() as (client, app):
        csrf = _register_user(client)
        thread_id = _thread(client, csrf)
        response = client.post(f"/api/threads/{thread_id}/runs/stream", json=_body(), headers={"X-CSRF-Token": csrf})
        assert response.status_code == 200, response.text
        run_id = response.headers["content-location"].rsplit("/", 1)[-1]
        _finish(client, app, thread_id, run_id, "success")
        _delivery(client, thread_id, run_id, expected="recovery.txt")
        _artifact(client, thread_id)
        assert scenario.native_calls == 1


@pytest.mark.parametrize("boundary", ["lead_initial", "child_after_write", "lead_review"])
def test_model_connection_retry_finishes_same_run_without_repeating_native_write(runtime_env, boundary):
    scenario, home = runtime_env
    scenario.release_child.set()
    model = scenario.child if boundary == "child_after_write" else scenario.lead
    original = model.script
    failures = []

    def interrupted(messages):
        at_boundary = (
            boundary == "lead_initial"
            or (boundary == "child_after_write" and scenario.native_calls == 1)
            or (boundary == "lead_review" and any(m.name == "result_review" for m in messages))
        )
        if at_boundary and not failures:
            failures.append(boundary)
            # The scenario counts completed responses; the real runtime separately
            # meters this failed provider attempt before retrying it.
            model.calls -= 1
            raise httpx.ReadError("isolated model connection interruption")
        return original(messages)

    model.script = interrupted
    with _server() as (client, app):
        csrf = _register_user(client)
        thread_id = _thread(client, csrf)
        response = client.post(f"/api/threads/{thread_id}/runs/stream", json=_body(),
                               headers={"X-CSRF-Token": csrf})
        assert response.status_code == 200, response.text
        run_id = response.headers["content-location"].rsplit("/", 1)[-1]
        _finish(client, app, thread_id, run_id, "success")
        delivery = _delivery(client, thread_id, run_id)
        assert failures == [boundary]
        assert (scenario.lead.calls, scenario.child.calls) == (2, 2)
        assert scenario.native_calls == 1 and not scenario.native_errors
        receipts = _native_receipts(home, run_id)
        assert len(receipts) == 1 and receipts[0]["state"] == "completed"
        saved = _snapshot(home, run_id)
        assert len(saved["children"]) == len(saved["result_refs"]["accepted"]) == 1
        assert saved["research"]["model_calls"] == 5
        # This scripted provider supplies no usage even for successful replies.
        assert saved["research"]["unknown_usage_calls"] == 5
        assert client.get(f"/api/threads/{thread_id}/runs/{run_id}/approvals").json()["approvals"] == []
        assert all("write_conversation_file" not in names for names in scenario.lead.tool_sets)
        _artifact(client, thread_id)
        assert _delivery(client, thread_id, run_id) == delivery
        assert _native_receipts(home, run_id) == receipts
        assert scenario.native_calls == 1


@pytest.mark.parametrize("cancel", [False, True])
def test_http_approval_replay_and_cancel_do_not_repeat_native_write_or_revive_stopped_run(runtime_env, cancel):
    scenario, home = runtime_env
    scenario.overwrite = True
    if cancel:
        scenario.release_native.clear()
    with _server() as (client, app):
        csrf = _register_user(client)
        thread_id = _thread(client, csrf)
        response = client.post(f"/api/threads/{thread_id}/runs", json=_body(), headers={"X-CSRF-Token": csrf})
        assert response.status_code == 200, response.text
        run_id = response.json()["run_id"]
        assert scenario.child_entered.wait(10)
        saved = _snapshot(home, run_id)
        assert len(saved["children"]) == 1
        phase_id = next(iter(saved["children"]))
        owner = client.get("/api/v1/auth/me").json()["id"]
        from app.ndt.conversation_files import _output_path
        path = _output_path(owner, thread_id, phase_id, "recovery.txt")
        path = _physical(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"Original fixture file")
        scenario.release_child.set()
        _wait_for_status(client, thread_id, run_id, "waiting_approval", timeout=15)
        url = f"/api/threads/{thread_id}/runs/{run_id}"
        approvals = client.get(url + "/approvals").json()["approvals"]
        assert len(approvals) == 1 and approvals[0]["state"] == "pending"
        assert scenario.native_calls == 0 and path.read_bytes() == b"Original fixture file"
        decision_url = url + f"/approvals/{approvals[0]['approval_id']}/decision"
        decision = {"revision": approvals[0]["revision"], "option_id": "once", "idempotency_key": "e2e-explicit-decision-0001"}
        decided = client.post(decision_url, json=decision, headers={"X-CSRF-Token": csrf})
        assert decided.status_code == 200, decided.text
        if cancel:
            assert scenario.native_entered.wait(10)
            with ThreadPoolExecutor(max_workers=1) as pool:
                duplicate = pool.submit(client.post, decision_url, json=decision, headers={"X-CSRF-Token": csrf})
                stopped = client.post(url + "/cancel?wait=false", headers={"X-CSRF-Token": csrf})
                scenario.release_native.set()
                assert stopped.status_code == 202, stopped.text
                replayed = duplicate.result(10)
                assert replayed.status_code in {200, 409}, replayed.text
            _wait_for_status(client, thread_id, run_id, "interrupted", timeout=15)
        else:
            # A fixture collision in a new random worker namespace is not an
            # owned create-chain: the final goal must not claim full completion.
            state = _finish(client, app, thread_id, run_id, "error")
            assert state["ndt_delivery"]["reason"] == "invalid_delivery"
            packet = _delivery(client, thread_id, run_id, expected=None)
            duplicate = client.post(decision_url, json=decision, headers={"X-CSRF-Token": csrf})
            assert duplicate.status_code == 200, duplicate.text
        assert scenario.native_calls == 1
        assert len(_native_receipts(home, run_id)) == 1
        # Cancellation does not promise to undo a write already admitted/in flight.
        deadline = time.monotonic() + 5
        while path.read_bytes() != BODY.encode() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert path.read_bytes() == BODY.encode()
        stamp = path.stat().st_mtime_ns
        cookies = dict(client.cookies)
        calls = (scenario.lead.calls, scenario.child.calls)
    with _server() as (client, app):
        client.cookies.update(cookies)
        repeated = client.post(decision_url, json=decision, headers={"X-CSRF-Token": csrf})
        assert repeated.status_code in ({200, 409} if cancel else {200}), repeated.text
        state = client.get(url).json()
        assert state["status"] == ("interrupted" if cancel else "error"), state
        if cancel:
            assert _snapshot(home, run_id)["stopped"] is True
            denied = client.post(url + "/resume-delivery", headers={"X-CSRF-Token": csrf})
            assert denied.status_code == 200 and denied.json() == {"status": "interrupted", "cursor": None}, denied.text
        else:
            assert _delivery(client, thread_id, run_id, expected=None) == packet
        assert scenario.native_calls == 1 and (scenario.lead.calls, scenario.child.calls) == calls
        assert len(_native_receipts(home, run_id)) == 1
        assert path.read_bytes() == BODY.encode() and path.stat().st_mtime_ns == stamp


def test_http_single_step_budget_approval_completes_owned_files_and_replay_is_idempotent(runtime_env):
    scenario, home = runtime_env
    scenario.budget_boundary = True
    scenario.release_child.set()
    from deerflow.config.app_config import get_app_config
    policy = get_app_config().subagents.approvals
    policy.max_tool_calls_per_phase = 1
    policy.max_model_calls_per_phase = 3
    with _server() as (client, app):
        csrf = _register_user(client)
        thread_id = _thread(client, csrf)
        body = _body()
        body["context"]["ndt_auto_approve_tools"] = False
        body["input"]["messages"][0]["content"] = scenario.question
        response = client.post(f"/api/threads/{thread_id}/runs", json=body, headers={"X-CSRF-Token": csrf})
        assert response.status_code == 200, response.text
        run_id = response.json()["run_id"]
        url = f"/api/threads/{thread_id}/runs/{run_id}"
        _finish(client, app, thread_id, run_id, "waiting_approval")
        approvals = client.get(url + "/approvals").json()["approvals"]
        assert len(approvals) == 1 and approvals[0]["state"] == "pending", approvals
        assert approvals[0]["kind"] == "stage", approvals[0]
        assert scenario.native_calls == 1
        decision_url = url + f"/approvals/{approvals[0]['approval_id']}/decision"
        decision = {"revision": approvals[0]["revision"], "option_id": "once", "idempotency_key": "e2e-budget-decision-0001"}
        result = client.post(decision_url, json=decision, headers={"X-CSRF-Token": csrf})
        assert result.status_code == 200, result.text
        _finish(client, app, thread_id, run_id, "success")
        packet = _delivery(client, thread_id, run_id)
        listing = client.get(f"/api/threads/{thread_id}/artifacts").json()
        assert listing["total"] == 2 and scenario.native_calls == 2
        for item in listing["artifacts"]:
            assert client.get(item["download_url"]).content == BODY.encode()
        state = _snapshot(home, run_id)
        assert len(state["children"]) == len(state["result_refs"]["accepted"]) == 1
        child = next(iter(state["children"].values()))
        assert len(child["response"]["delegation_receipt"]["conversation_outputs"]) == 2
        assert child["stage"] == 2
        receipts = _native_receipts(home, run_id)
        assert len(receipts) == 2 and all(row["state"] == "completed" for row in receipts)
        outputs = [json.loads(row["response"]["content"])["conversation_output"] for row in receipts]
        assert {output["filename"] for output in outputs} == {"recovery.txt", "copy.txt"}
        assert all(output["before_version"] == "absent" for output in outputs)
        assert len(client.get(url + "/approvals").json()["approvals"]) == 1
        calls = (scenario.lead.calls, scenario.child.calls)
        cookies = dict(client.cookies)
        repeated = client.post(decision_url, json=decision, headers={"X-CSRF-Token": csrf})
        assert repeated.status_code == 200, repeated.text
        assert scenario.native_calls == 2 and (scenario.lead.calls, scenario.child.calls) == calls
        assert _native_receipts(home, run_id) == receipts
    with _server() as (client, app):
        client.cookies.update(cookies)
        assert _delivery(client, thread_id, run_id) == packet
        repeated = client.post(decision_url, json=decision, headers={"X-CSRF-Token": csrf})
        assert repeated.status_code == 200, repeated.text
        assert scenario.native_calls == 2 and (scenario.lead.calls, scenario.child.calls) == calls
