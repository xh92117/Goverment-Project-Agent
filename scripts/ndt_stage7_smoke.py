"""Real Gateway/Cookie/CSRF/stream runtime, with an explicitly scripted local model."""

import asyncio
import json
import os
import socket
from pathlib import Path
from uuid import uuid4

import httpx
import uvicorn
import yaml
from fastapi import FastAPI, Request
from fastapi.responses import StreamingResponse


async def agent_probe(client, sessions):
    config_path = Path(os.environ["AGENT_BASE_CONFIG_PATH"]).resolve()
    if not config_path.parent.name.startswith("ndt-stage0-"):
        raise RuntimeError("This probe requires the disposable baseline configuration")
    original_config = config_path.read_text(encoding="utf-8")
    memory_recall = yaml.safe_load(original_config).get("memory", {}).get("engineering", {}).get("recall_enabled", False)
    original_no_proxy = os.environ.get("NO_PROXY")
    os.environ["NO_PROXY"] = "127.0.0.1,localhost"
    model_app = FastAPI()
    received = []
    child_results = []
    file_deliveries = []
    file_reads = []

    @model_app.post("/v1/chat/completions")
    async def complete(request: Request):
        body = await request.json()
        names = {item["function"]["name"] for item in body["tools"]}
        memory_tools = names & {"memory_search", "memory_get"}
        if memory_tools:
            assert memory_recall and memory_tools == {"memory_search", "memory_get"}
            names -= memory_tools
        has_stage_progress = "stage_progress" in names
        names.discard("stage_progress")
        has_delivery = "ndt_delivery" in names
        names.discard("ndt_delivery")
        is_parent = names == {"ndt_action", "ask_clarification"}
        messages = body["messages"]
        tool_messages = [message for message in messages if message["role"] == "tool"]
        file_mode = "STANDALONE_FILE_SMOKE" in json.dumps(messages, ensure_ascii=False)
        user_task = next((m["content"] for m in reversed(messages) if m["role"] == "user" and not m.get("name")), "")

        def invoke(name, call_id, arguments):
            return {"tool_calls": [{"index": 0, "id": call_id, "type": "function", "function": {
                "name": name, "arguments": json.dumps(arguments, ensure_ascii=False)}}]}, "tool_calls"

        def delivered(text):
            if not has_delivery:
                return {"content": text}, "stop"
            source_ids = [tool_messages[-1]["tool_call_id"]]
            return invoke("ndt_delivery", "lead-delivery", {"kind": "professional", "answer": text,
                "source_call_ids": source_ids, "goal_results": [{"goal_id": "g1", "status": "completed",
                    "answer": text, "source_call_ids": source_ids}]})

        if names == {"review_child_request"}:
            proposal = json.loads(messages[-1]["content"])
            assert proposal["operation"] == "write_conversation_file" and file_mode, proposal["operation"]
            delta, finish = invoke("review_child_request", "lead-approval-review", {
                "decision": "present", "summary": "已核对本次文件交付的任务范围，请确认写入会话文件。"})
        elif messages[-1].get("name") == "goal_intake":
            assert has_delivery and user_task
            delta, finish = invoke("ndt_delivery", "lead-intake", {"kind": "route",
                "routes": [{"outcome_basis": user_task, "task": user_task, "role": "outcome", "need": "expert" if file_mode else "project",
                            "output": "answer", "operation": "read"}]})
        elif has_stage_progress and (not names or (tool_messages and (not file_mode or len(tool_messages) >= 2))):
            summary = "文件已处理，请在会话文件区下载。" if file_mode else "合成模型流程检查完成。"
            if file_mode:
                assert "/mnt/user-data/outputs/" in tool_messages[-1]["content"]
            else:
                value = json.loads(tool_messages[-1]["content"])
                assert value["data"]["project_id"] == "agent-only-a"
                child_results.append(value)
            delta = {"tool_calls": [{"index": 0, "id": "stage-report", "type": "function", "function": {
                "name": "stage_progress", "arguments": json.dumps({"outcome": "complete", "summary": summary, "remaining": []}, ensure_ascii=False)}}]}
            finish = "tool_calls"
        elif file_mode and names == {"read_conversation_file", "write_conversation_file"}:
            if len(tool_messages) == 0:
                delta = {"tool_calls": [{"index": 0, "id": "file-read", "type": "function", "function": {"name": "read_conversation_file", "arguments": json.dumps({"filename": "input.csv"})}}]}
                finish = "tool_calls"
            elif len(tool_messages) == 1:
                assert "42" in tool_messages[-1]["content"], tool_messages[-1]
                file_reads.append(tool_messages[-1])
                delta = {"tool_calls": [{"index": 0, "id": "file-write", "type": "function", "function": {"name": "write_conversation_file", "arguments": json.dumps({"filename": "answer.md", "content": "# 处理结果\n\n42\n"}, ensure_ascii=False)}}]}
                finish = "tool_calls"
            else:
                assert "/mnt/user-data/outputs/" in tool_messages[-1]["content"], tool_messages[-1]
                delta, finish = delivered("文件已处理，请在会话文件区下载。")
        elif file_mode and is_parent:
            if tool_messages:
                value = json.loads(tool_messages[-1]["content"])
                assert value["data"]["expert"] == "temporary" and value["data"]["execution_status"] == "completed", value
                file_deliveries.append(value)
                delta, finish = delivered("文件已处理，请在会话文件区下载。")
            else:
                assert "<uploaded_files>" in json.dumps(messages, ensure_ascii=False), messages
                delta, finish = invoke("ndt_action", "file-delegate", {"action": {"operation": "delegate_temporary",
                    "role": "会话文本处理", "task": user_task, "user_goal_ids": ["g1"],
                    "tools": ["read_conversation_file", "write_conversation_file"]}})
        elif tool_messages:
            assert is_parent or names == {"ndt_action"}
            value = json.loads(tool_messages[-1]["content"])
            if is_parent:
                assert value["data"]["expert"] == "temporary"
                assert value["data"]["role"] == "项目背景整理人员"
                assert value["data"]["answer"] == "合成模型流程检查完成。"
                received.append(value)
            else:
                assert value["data"]["project_id"] == "agent-only-a"
                child_results.append(value)
            delta, finish = delivered("合成模型流程检查完成。") if is_parent else ({"content": "合成模型流程检查完成。"}, "stop")
        else:
            assert is_parent or names == {"ndt_action"}
            delta = {
                "tool_calls": [
                    {
                        "index": 0,
                        "id": "project-call",
                        "type": "function",
                        "function": {
                            "name": "ndt_action",
                            "arguments": json.dumps({"action": {"operation": "delegate_temporary", "role": "项目背景整理人员",
                                "task": user_task, "user_goal_ids": ["g1"], "tools": ["ndt_action"]} if is_parent else {"operation": "project"}}),
                        },
                    }
                ]
            }
            finish = "tool_calls"
        if body.get("stream"):

            async def events():
                for chunk, reason in ((delta, None), ({}, finish)):
                    yield (
                        "data: "
                        + json.dumps(
                            {
                                "id": "synthetic",
                                "object": "chat.completion.chunk",
                                "created": 0,
                                "model": "ndt-smoke",
                                "choices": [
                                    {
                                        "index": 0,
                                        "delta": chunk,
                                        "finish_reason": reason,
                                    }
                                ],
                            }
                        )
                        + "\n\n"
                    )
                yield "data: [DONE]\n\n"

            return StreamingResponse(events(), media_type="text/event-stream")
        message = {"role": "assistant", **delta}
        for call in message.get("tool_calls", []):
            call.pop("index", None)
        return {
            "id": "synthetic",
            "object": "chat.completion",
            "created": 0,
            "model": "ndt-smoke",
            "choices": [{"index": 0, "message": message, "finish_reason": finish}],
        }

    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    server = uvicorn.Server(uvicorn.Config(model_app, log_level="warning"))
    task = asyncio.create_task(server.serve(sockets=[listener]))
    try:
        async with asyncio.timeout(15):
            while not server.started:
                if task.done():
                    await task
                await asyncio.sleep(0.05)
        config = yaml.safe_load(original_config)
        config.setdefault("subagents", {})["enabled"] = True
        config["subagents"]["timeout_seconds"] = 35
        config["models"] = [
            {
                "name": "ndt-smoke",
                "use": "langchain_openai:ChatOpenAI",
                "model": "ndt-smoke",
                "base_url": f"http://127.0.0.1:{listener.getsockname()[1]}/v1",
                "api_key": "synthetic-local-only",
                "supports_thinking": False,
            }
        ]
        config_path.write_text(yaml.safe_dump(config), encoding="utf-8")
        origin = str(client.base_url).rstrip("/")

        async def post(path, body, **kwargs):
            headers = {
                "Origin": origin,
                "X-CSRF-Token": client.cookies.get("csrf_token", ""),
                **kwargs,
            }
            response = await client.post(path, json=body, headers=headers, timeout=45)
            assert response.status_code == 200, (
                path,
                response.status_code,
                response.text,
            )
            return response.json()

        client.cookies = httpx.Cookies(sessions["owner-a"])
        await post(
            "/api/ndt/projects",
            {
                "name": "Agent synthetic project",
                "project_id": "agent-only-a",
                "metadata": {"schema_version": "1.0.0", "method": "impact_echo"},
            },
            **{"Idempotency-Key": "agent-project"},
        )
        for identity in ("owner-a", "owner-b", "admin"):
            client.cookies = httpx.Cookies(sessions[identity])
            legacy = await post(
                "/api/threads",
                {"thread_id": str(uuid4()), "metadata": {"assistant_id": "ndt"}},
            )
            denied = await client.post(
                f"/api/threads/{legacy['thread_id']}/runs/wait",
                json={
                    "assistant_id": "ndt",
                    "input": {"messages": [{"role": "user", "content": "读取当前项目"}]},
                    "context": {"project_id": "agent-only-a"},
                },
                headers={"Origin": origin, "X-CSRF-Token": client.cookies.get("csrf_token", "")},
            )
            assert denied.status_code == 409, denied.text
            thread = await post(
                "/api/threads",
                {
                    "thread_id": str(uuid4()),
                    "assistant_id": "ndt",
                    "metadata": {"source": "ndt-workbench", "project_id": "agent-only-a", "ndt_mode": "qa"},
                },
            )
            if identity == "owner-a":
                preview = await post("/api/memory/engineering/context", {
                    "thread_id": thread["thread_id"], "project_id": "agent-only-a", "mode": "qa", "draft": "读取当前项目"})
                assert preview["used_tokens"] > 0 and preview["input_limit"] > 0
                assert preview["count_method"] in {"model_estimate", "byte_upper_bound"}
                assert not received  # Preview never reaches the scripted provider.
            run_body = {
                    "assistant_id": "ndt",
                    "input": {"messages": [{"role": "user", "content": "读取当前项目"}]},
                    "stream_mode": ["messages", "updates", "custom"],
                    "context": {
                        "project_id": "agent-only-a",
                        "user_id": "forged",
                        "subagent_enabled": True,
                        "is_bootstrap": True,
                    },
                }
            if identity == "owner-a":
                response = await client.post(f"/api/threads/{thread['thread_id']}/runs/stream", json=run_body,
                    headers={"Origin": origin, "X-CSRF-Token": client.cookies.get("csrf_token", "")}, timeout=45)
                assert response.status_code == 200, response.text
                if config.get("memory", {}).get("engineering", {}).get("archive_enabled"):
                    assert "event: custom" in response.text and '"context_budget"' in response.text
                result = {"stream_completed": True}
            else:
                result = await post(f"/api/threads/{thread['thread_id']}/runs/wait", run_body)
            runs = await client.get(f"/api/threads/{thread['thread_id']}/runs")
            assert runs.status_code == 200
            assert runs.json()[0]["status"] == ("success" if identity == "owner-a" else "error"), (result, runs.text)
            if identity == "owner-a":
                assert received, result
                restored = await post("/api/memory/engineering/context", {
                    "thread_id": thread["thread_id"], "project_id": "agent-only-a", "mode": "qa"})
                assert restored["used_tokens"] > 0 and restored["includes_draft"] is False
        assert len(received) == 1  # Denied runs never reach the model.
        assert len(child_results) == 1
        await conversation_file_probe(client, sessions, post, origin, file_deliveries, file_reads)
        print(
            "PASS NDT Agent: real Cookie/CSRF + Gateway graph + local scripted OpenAI stream + temporary worker + scoped project tool; owner/admin denial before model, main only delegates. Not a real-model business evaluation.",
            flush=True,
        )
    finally:
        config_path.write_text(original_config, encoding="utf-8")
        if original_no_proxy is None:
            os.environ.pop("NO_PROXY", None)
        else:
            os.environ["NO_PROXY"] = original_no_proxy
        server.should_exit = True
        await asyncio.wait_for(task, timeout=15)
        listener.close()


async def conversation_file_probe(client, sessions, post, origin, file_deliveries, file_reads):
    """Exercise upload, delegated text processing, download, and HTTP isolation."""
    client.cookies = httpx.Cookies(sessions["owner-a"])
    thread = await post(
        "/api/threads",
        {
            "thread_id": str(uuid4()),
            "assistant_id": "ndt",
            "metadata": {"source": "ndt-workbench", "project_id": "", "ndt_mode": "general"},
        },
    )
    thread_id = thread["thread_id"]
    base = f"/api/threads/{thread_id}"
    denied = await client.post(base + "/uploads", files={"files": ("input.csv", b"value\n42\n", "text/csv")})
    assert denied.status_code == 403, denied.text
    uploaded = await client.post(
        base + "/uploads",
        files={"files": ("input.csv", b"value\n42\n", "text/csv")},
        headers={"Origin": origin, "X-CSRF-Token": client.cookies.get("csrf_token", "")},
    )
    assert uploaded.status_code == 200 and uploaded.json()["success"], uploaded.text
    file_info = uploaded.json()["files"][0]
    assert file_info["filename"] == "input.csv" and file_info["size"] == len(b"value\n42\n")
    await post(
        base + "/runs/wait",
        {
            "assistant_id": "ndt",
            "input": {"messages": [{"type": "human", "content": "STANDALONE_FILE_SMOKE 处理本次上传的文件", "additional_kwargs": {"files": [{"filename": file_info["filename"], "size": file_info["size"]}]}}]},
            "context": {"project_id": "", "ndt_mode": "general", "subagent_enabled": True},
        },
    )
    runs = await client.get(base + "/runs")
    run = runs.json()[0]
    assert run["status"] == "waiting_approval", runs.text
    assert len(file_reads) == 1 and not file_deliveries
    approvals_path = base + f"/runs/{run['run_id']}/approvals"
    approvals = (await client.get(approvals_path)).json()
    proposal = next(row for row in approvals["approvals"] if row["state"] == "pending")
    assert proposal["summary"] == "已核对本次文件交付的任务范围，请确认写入会话文件。", proposal
    # Ordinary messages cannot substitute for selecting an approval option.
    denied = await client.post(base + "/runs", json={"assistant_id": "ndt", "input": {"messages": [{"type": "human", "content": "continue"}]},
              "context": {"project_id": "", "ndt_mode": "general"}}, headers={"Origin": origin, "X-CSRF-Token": client.cookies.get("csrf_token", "")})
    assert denied.status_code == 409, denied.text
    decision = {"option_id": "once", "revision": proposal["revision"], "idempotency_key": "smoke-explicit-file-write"}
    await post(approvals_path + f"/{proposal['approval_id']}/decision", decision)
    async with asyncio.timeout(30):
        while True:
            runs = await client.get(base + "/runs")
            if runs.json()[0]["status"] not in {"pending", "running"}:
                break
            await asyncio.sleep(0.1)
    assert runs.status_code == 200 and runs.json()[0]["status"] == "success", runs.text
    assert len(file_reads) == 1 and len(file_deliveries) == 1
    listed = await client.get(base + "/artifacts")
    assert listed.status_code == 200 and listed.json()["total"] == 1, listed.text
    artifact = listed.json()["artifacts"][0]
    assert artifact["name"].endswith("-answer.md")
    downloaded = await client.get(artifact["download_url"])
    assert downloaded.status_code == 200 and downloaded.content == "# 处理结果\n\n42\n".encode(), downloaded.text

    client.cookies = httpx.Cookies(sessions["owner-b"])
    for path in (base + "/uploads/list", base + "/artifacts", artifact["download_url"]):
        response = await client.get(path)
        assert response.status_code == 404, (path, response.status_code, response.text)

    client.cookies = httpx.Cookies(sessions["owner-a"])
    other = await post(
        "/api/threads",
        {"thread_id": str(uuid4()), "assistant_id": "ndt", "metadata": {"source": "ndt-workbench", "project_id": "", "ndt_mode": "general"}},
    )
    other_base = f"/api/threads/{other['thread_id']}"
    other_uploads = await client.get(other_base + "/uploads/list")
    other_artifacts = await client.get(other_base + "/artifacts")
    assert other_uploads.status_code == 200 and other_uploads.json()["count"] == 0, other_uploads.text
    assert other_artifacts.status_code == 200 and other_artifacts.json()["total"] == 0, other_artifacts.text
    wrong_thread_path = artifact["download_url"].replace(base + "/artifacts", other_base + "/artifacts", 1)
    assert (await client.get(wrong_thread_path)).status_code == 404
    print("PASS standalone files: HTTP upload, temporary read/write, artifact download, CSRF and owner/thread isolation", flush=True)
