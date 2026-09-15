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
    config_path = Path(os.environ["DEER_FLOW_CONFIG_PATH"]).resolve()
    if not config_path.parent.name.startswith("ndt-stage0-"):
        raise RuntimeError("This probe requires the disposable baseline configuration")
    original_config = config_path.read_text(encoding="utf-8")
    original_no_proxy = os.environ.get("NO_PROXY")
    os.environ["NO_PROXY"] = "127.0.0.1,localhost"
    model_app = FastAPI()
    received = []

    @model_app.post("/v1/chat/completions")
    async def complete(request: Request):
        body = await request.json()
        assert {item["function"]["name"] for item in body["tools"]} == {
            "ndt_action",
            "ask_clarification",
        }
        messages = body["messages"]
        tool_messages = [message for message in messages if message["role"] == "tool"]
        if tool_messages:
            value = json.loads(tool_messages[-1]["content"])
            assert value["data"]["project_id"] == "agent-only-a"
            received.append(value)
            delta, finish = {"content": "合成模型流程检查完成。"}, "stop"
        else:
            delta = {
                "tool_calls": [
                    {
                        "index": 0,
                        "id": "project-call",
                        "type": "function",
                        "function": {
                            "name": "ndt_action",
                            "arguments": json.dumps({"action": {"operation": "project"}}),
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
            thread = await post(
                "/api/threads",
                {"thread_id": str(uuid4()), "metadata": {"assistant_id": "ndt"}},
            )
            result = await post(
                f"/api/threads/{thread['thread_id']}/runs/wait",
                {
                    "assistant_id": "ndt",
                    "input": {"messages": [{"role": "user", "content": "读取当前项目"}]},
                    "context": {
                        "project_id": "agent-only-a",
                        "user_id": "forged",
                        "subagent_enabled": True,
                        "is_bootstrap": True,
                    },
                },
            )
            runs = await client.get(f"/api/threads/{thread['thread_id']}/runs")
            assert runs.status_code == 200
            assert runs.json()[0]["status"] == ("success" if identity == "owner-a" else "error"), (result, runs.text)
            if identity == "owner-a":
                assert received, result
            assert len(received) == 1  # Denied runs never reach the model.
        print(
            "PASS NDT Agent: real Cookie/CSRF + Gateway graph + local scripted OpenAI stream + NDT project tool; owner/admin denial before model, fixed tool list despite runtime overrides. Not a real-model business evaluation.",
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
