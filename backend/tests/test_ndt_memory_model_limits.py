"""Offline constructor checks for durable background-memory call limits."""

import copy
import json

import httpx
import pytest
from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel
from langchain_core.messages import AIMessage
from langchain_openai import ChatOpenAI
from pydantic import Field

from app.ndt.memory import worker
from deerflow.config.app_config import AppConfig
from deerflow.config.model_config import ModelConfig
from deerflow.models import factory
from test_ndt_memory_engineering import archived_job, memory as memory


class OfflineMemoryModel(FakeMessagesListChatModel):
    responses: list = Field(default_factory=lambda: [AIMessage(content='{"candidates": []}')])
    max_retries: int = 2
    max_tokens: int = 10
    temperature: float = 0.5
    extra_body: dict = Field(default_factory=dict)
    thinking: dict | None = None


@pytest.mark.asyncio
@pytest.mark.parametrize("disabled", [
    None,
    {},
    {"max_retries": 4, "max_tokens": 99999, "temperature": 0.25,
     "extra_body": {"thinking": {"type": "disabled"}, "offline_hint": "keep"}},
], ids=["automatic-thinking-disable", "explicit-empty", "conflicting-limits"])
async def test_memory_worker_limits_survive_real_factory_precedence(memory, monkeypatch, disabled):
    _, claim = await archived_job(memory)
    model_config = ModelConfig(name="offline-memory", use="offline:MemoryModel", model="offline",
        max_retries=9, max_tokens=88888, thinking={"type": "enabled"}, when_thinking_disabled=disabled)
    app_config = AppConfig(models=[model_config], memory=memory.config,
        sandbox={"use": "deerflow.sandbox.local:LocalSandboxProvider"})
    before = copy.deepcopy(model_config.model_dump())
    constructed = []
    monkeypatch.setattr(factory, "resolve_class", lambda *args: OfflineMemoryModel)
    actual_factory = factory.create_chat_model

    def construct(**kwargs):
        assert kwargs["thinking_enabled"] is False and kwargs["attach_tracing"] is False
        model = actual_factory(**kwargs)
        constructed.append(model)
        return model

    monkeypatch.setattr(worker, "create_chat_model", construct)
    await worker.MemoryWorker(memory.sf, app_config).process(memory, claim)
    assert len(constructed) == 1
    model = constructed[0]
    assert model.max_retries == 0
    assert model.max_tokens == memory.config.engineering.reserve_output_tokens
    assert model_config.model_dump() == before
    if disabled is None:
        assert model.thinking == {"type": "disabled"}
    if disabled:
        assert model.temperature == disabled["temperature"]
        assert model.extra_body == disabled["extra_body"]
    status = (await memory.status())["jobs"][0]
    assert status["state"] == "succeeded" and status["usage"][0]["billable_calls"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("location, container, token_key", [
    ("model", "model_kwargs", "max_completion_tokens"),
    ("disabled", "model_kwargs", "max_completion_tokens"),
    ("model", "extra_body", "max_completion_tokens"),
    ("disabled", "extra_body", "max_completion_tokens"),
    ("model", "extra_body", "max_tokens"),
    ("disabled", "extra_body", "max_tokens"),
])
async def test_nested_limits_reach_actual_sdk_http_body_without_mutating_source(
    memory, monkeypatch, location, container, token_key,
):
    _, claim = await archived_job(memory)
    settings = {"temperature": 0.25,
        "extra_body": {"thinking": {"type": "disabled"}, "offline_hint": "keep"}}
    settings[container] = {**settings.get(container, {}), token_key: 99999}
    if container == "extra_body":
        settings[container]["max_retries"] = 4
    options = {"when_thinking_disabled": settings} if location == "disabled" else settings
    model_config = ModelConfig(name="offline-http-body", use="langchain_openai:ChatOpenAI", model="gpt-4o",
        api_key="offline-test-placeholder", base_url="https://offline.invalid/v1",
        max_retries=7, max_tokens=88888, **options)
    app_config = AppConfig(models=[model_config], memory=memory.config,
        sandbox={"use": "deerflow.sandbox.local:LocalSandboxProvider"})
    before = json.dumps(model_config.model_dump(), sort_keys=True)
    constructed, sent = [], []

    def respond(request):
        assert request.url.host == "offline.invalid"
        sent.append(json.loads(request.content))
        return httpx.Response(200, json={"id": "offline", "object": "chat.completion", "created": 0,
            "model": "gpt-4o", "choices": [{"index": 0, "message": {"role": "assistant",
                "content": '{"candidates": []}'}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}})

    actual_factory = factory.create_chat_model
    with httpx.Client(transport=httpx.MockTransport(respond)) as sync_client:
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as async_client:
            def construct(**kwargs):
                model = actual_factory(http_client=sync_client, http_async_client=async_client,
                    custom_get_token_ids=lambda text: list(range(len(text.encode("utf-8")))), **kwargs)
                constructed.append(model)
                return model

            monkeypatch.setattr(worker, "create_chat_model", construct)
            await worker.MemoryWorker(memory.sf, app_config).process(memory, claim)
    assert json.dumps(model_config.model_dump(), sort_keys=True) == before
    assert len(constructed) == len(sent) == 1
    assert constructed[0].max_retries == 0
    assert sent[0]["max_completion_tokens"] == memory.config.engineering.reserve_output_tokens
    if container == "extra_body":
        assert sent[0][token_key] == memory.config.engineering.reserve_output_tokens
        assert sent[0]["max_retries"] == 0
    assert sent[0]["temperature"] == 0.25
    assert sent[0]["thinking"] == {"type": "disabled"} and sent[0]["offline_hint"] == "keep"
    status = (await memory.status())["jobs"][0]
    assert status["state"] == "succeeded" and status["usage"][0]["tokens"]["total_tokens"] == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("alias_location", ["model", "disabled"])
async def test_openai_output_alias_is_bounded_in_actual_request_payload(memory, monkeypatch, alias_location):
    _, claim = await archived_job(memory)
    options = {"max_completion_tokens": 99999}
    if alias_location == "disabled":
        options = {"when_thinking_disabled": options}
    model_config = ModelConfig(name="offline-openai", use="langchain_openai:ChatOpenAI", model="gpt-4o",
        api_key="offline-test-placeholder", max_retries=7, max_tokens=88888, **options)
    app_config = AppConfig(models=[model_config], memory=memory.config,
        sandbox={"use": "deerflow.sandbox.local:LocalSandboxProvider"})
    before = copy.deepcopy(model_config.model_dump())
    constructed = []

    def refuse_http(request):
        raise AssertionError("The offline constructor test must not send HTTP")

    async def offline_response(self, *args, **kwargs):
        return AIMessage(content='{"candidates": []}')

    monkeypatch.setattr(ChatOpenAI, "ainvoke", offline_response)
    actual_factory = factory.create_chat_model
    with httpx.Client(transport=httpx.MockTransport(refuse_http)) as sync_client:
        async with httpx.AsyncClient(transport=httpx.MockTransport(refuse_http)) as async_client:
            def construct(**kwargs):
                model = actual_factory(http_client=sync_client, http_async_client=async_client,
                    custom_get_token_ids=lambda text: list(range(len(text.encode("utf-8")))), **kwargs)
                constructed.append(model)
                return model

            monkeypatch.setattr(worker, "create_chat_model", construct)
            await worker.MemoryWorker(memory.sf, app_config).process(memory, claim)
            assert len(constructed) == 1
            model = constructed[0]
            payload = model._get_request_payload("synthetic offline source")
            assert model.max_retries == 0
            assert model.max_tokens == memory.config.engineering.reserve_output_tokens
            assert payload["max_completion_tokens"] == memory.config.engineering.reserve_output_tokens
    assert model_config.model_dump() == before


@pytest.mark.asyncio
@pytest.mark.parametrize("client_location", ["model", "disabled"])
async def test_existing_injected_clients_and_counter_remain_usable(memory, monkeypatch, client_location):
    _, claim = await archived_job(memory)
    sent, constructed = [], []

    def respond(request):
        assert request.url.host == "offline.invalid"
        sent.append(json.loads(request.content))
        return httpx.Response(200, json={"id": "offline", "object": "chat.completion", "created": 0,
            "model": "gpt-4o", "choices": [{"index": 0, "message": {"role": "assistant",
                "content": '{"candidates": []}'}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}})

    def counter(text):
        return list(range(len(text.encode("utf-8"))))
    actual_factory = factory.create_chat_model
    with httpx.Client(transport=httpx.MockTransport(respond)) as sync_client:
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as async_client:
            settings = {"http_client": sync_client, "http_async_client": async_client,
                "custom_get_token_ids": counter, "model_kwargs": {"max_completion_tokens": 99999}}
            options = {"when_thinking_disabled": settings} if client_location == "disabled" else settings
            model_config = ModelConfig(name="offline-injected", use="langchain_openai:ChatOpenAI", model="gpt-4o",
                api_key="offline-test-placeholder", base_url="https://offline.invalid/v1", **options)
            app_config = AppConfig(models=[model_config], memory=memory.config,
                sandbox={"use": "deerflow.sandbox.local:LocalSandboxProvider"})
            before = model_config.model_dump()

            def construct(**kwargs):
                model = actual_factory(**kwargs)
                constructed.append(model)
                return model

            monkeypatch.setattr(worker, "create_chat_model", construct)
            await worker.MemoryWorker(memory.sf, app_config).process(memory, claim)
            assert len(constructed) == len(sent) == 1
            model = constructed[0]
            assert model.http_client is sync_client and model.http_async_client is async_client
            assert model.custom_get_token_ids is counter
            assert model.max_retries == 0 and sent[0]["max_completion_tokens"] == memory.config.engineering.reserve_output_tokens
            assert model_config.model_dump() == before
            status = (await memory.status())["jobs"][0]
            assert status["state"] == "succeeded" and status["usage"][0]["tokens"]["total_tokens"] == 2
