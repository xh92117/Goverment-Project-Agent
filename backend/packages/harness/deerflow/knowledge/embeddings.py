"""Optional real-embedding boundary for knowledge retrieval.

The local feature-hash vector remains an offline fallback.  When configured,
any LangChain-compatible Embeddings implementation can replace it without
coupling the knowledge package to one provider.
"""

from __future__ import annotations

import hashlib
import importlib
import json
import logging
import os
import threading
import time
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

from deerflow.config import get_app_config

logger = logging.getLogger(__name__)

LOCAL_HASH_SIGNATURE = "local-feature-hash-v1"
_provider_lock = threading.Lock()
_provider_cache: dict[str, Any] = {}
_transport_clients: dict[str, Any] = {}
_transport_activity: dict[str, tuple[str, float]] = {}
_override: ContextVar[Any] = ContextVar("knowledge_embedding_config", default=None)
_transport_metrics: ContextVar[Any] = ContextVar("embedding_transport_metrics", default=None)
_TRANSPORT_PHASES = {
    "connection.connect_tcp": "embedding_connect_ms",  # Includes DNS resolution.
    "connection.start_tls": "embedding_tls_ms",
    **{f"{version}.{phase}": field for version in ("http11", "http2") for phase, field in (
        ("send_request_headers", "embedding_send_ms"), ("send_request_body", "embedding_send_ms"),
        ("receive_response_headers", "embedding_response_wait_ms"), ("receive_response_body", "embedding_read_ms"))},
}


@contextmanager
def transport_timing(metrics):
    """Numeric, request-local timings; response wait includes network and service.

    No URL, headers, body or exception text is retained. Custom transports are
    left alone and report observed=False, rather than a measured zero latency.
    """
    metrics.update(embedding_transport_observed=False, embedding_http_version=0, embedding_http_requests=0, embedding_connections=0,
                   embedding_transport_errors=0, **dict.fromkeys(set(_TRANSPORT_PHASES.values()), 0.0))
    token = _transport_metrics.set(metrics)
    try:
        yield
    finally:
        _transport_metrics.reset(token)


def _trace_embedding_request(request):
    metrics = _transport_metrics.get()
    if metrics is None or "trace" in request.extensions:
        return
    metrics["embedding_http_requests"] += 1
    pending = {}

    def trace(event, info):
        phase, _, stage = event.rpartition(".")
        field = _TRANSPORT_PHASES.get(phase)
        if field is None:
            return
        metrics["embedding_transport_observed"] = True
        if phase.startswith(("http11.", "http2.")):
            metrics["embedding_http_version"] = 2 if phase.startswith("http2.") else 1
        if stage == "started":
            pending[phase] = time.perf_counter()
            if phase == "connection.connect_tcp":
                metrics["embedding_connections"] += 1
        elif stage in {"complete", "failed"} and phase in pending:
            metrics[field] = round(metrics[field] + (time.perf_counter() - pending.pop(phase)) * 1000, 2)
            metrics["embedding_transport_errors"] += int(stage == "failed")

    request.extensions["trace"] = trace


def _embedding_config():
    return _override.get() or get_app_config().knowledge_retrieval.embedding


@contextmanager
def using_config(config):
    """Bind a snapshot's provider to this call without changing other requests."""
    token = _override.set(config)
    try:
        yield
    finally:
        _override.reset(token)


def configured_embedding_signature() -> str:
    config = _embedding_config()
    if not config.enabled:
        return LOCAL_HASH_SIGNATURE
    public_config = {key: value for key, value in config.provider_kwargs().items() if key not in {"api_key", "token"}}
    digest = hashlib.sha256(json.dumps(public_config, sort_keys=True, default=str).encode("utf-8")).hexdigest()[:16]
    return f"{config.use}:{digest}"


def _provider_cache_key():
    config = _embedding_config()
    signature = configured_embedding_signature()
    # Credentials are not part of vector identity, but rotating them must rebuild the client.
    return signature + hashlib.sha256(json.dumps(config.provider_kwargs(), sort_keys=True, default=str).encode()).hexdigest()


def _provider() -> Any:
    config = _embedding_config()
    if not config.enabled:
        return None
    cache_key = _provider_cache_key()
    with _provider_lock:
        cached = _provider_cache.get(cache_key)
        if cached is not None:
            return cached
        module_name, separator, class_name = config.use.partition(":")
        if not separator or not module_name or not class_name:
            raise ValueError("knowledge_retrieval.embedding.use must use the 'module:Class' format.")
        provider_class = getattr(importlib.import_module(module_name), class_name)
        kwargs = config.provider_kwargs()
        client = None
        if config.use == "langchain_openai:OpenAIEmbeddings" and not any(kwargs.get(k) for k in ("http_client", "http_async_client", "openai_proxy")):
            import httpx
            from openai import DefaultHttpxClient
            from openai._constants import DEFAULT_CONNECTION_LIMITS
            # Keep the SDK's capacity, certificate verification and proxy behavior.
            # Measured HTTP/2 connections became unusable after 45s idle.
            # Recent active clients are kept warm separately, without model calls.
            def on_request(request):
                if request.method != "HEAD":
                    with _provider_lock:
                        if cache_key in _transport_activity:
                            endpoint, _ = _transport_activity[cache_key]
                            _transport_activity[cache_key] = (endpoint, time.monotonic())
                _trace_embedding_request(request)
            client = DefaultHttpxClient(limits=httpx.Limits(
                max_connections=DEFAULT_CONNECTION_LIMITS.max_connections,
                max_keepalive_connections=DEFAULT_CONNECTION_LIMITS.max_keepalive_connections,
                keepalive_expiry=20), http2=os.environ.get("NDT_EMBEDDING_HTTP2", "1") != "0",
                event_hooks={"request": [on_request]})
            kwargs["http_client"] = client
        try:
            provider = provider_class(**kwargs)
            if not callable(getattr(provider, "embed_documents", None)) or not callable(getattr(provider, "embed_query", None)):
                raise TypeError(f"{config.use} is not a LangChain-compatible Embeddings provider.")
        except Exception:
            if client is not None:
                client.close()
            raise
        _provider_cache[cache_key] = provider
        if client is not None:
            _transport_clients[cache_key] = client
            endpoint = kwargs.get("base_url") or kwargs.get("openai_api_base")
            if endpoint:
                _transport_activity[cache_key] = (endpoint, time.monotonic())
        return provider


def warm_connection() -> bool:
    """Initialize a configured client and its connection, without embedding text.

    HEAD carries no API credential or query, and never follows redirects. A 404
    still establishes TLS; this is not a model/authentication health check.
    """
    config = _embedding_config()
    if not config.enabled or config.use != "langchain_openai:OpenAIEmbeddings":
        return False
    endpoint = config.provider_kwargs().get("base_url") or config.provider_kwargs().get("openai_api_base")
    if not endpoint:
        return False
    _provider()
    with _provider_lock:
        client = _transport_clients.get(_provider_cache_key())
    if client is None:
        return False
    import httpx
    # Cold TLS on the measured provider can exceed five seconds. Allow that
    # cost during startup; keep response/read stalls bounded separately.
    client.head(endpoint, timeout=httpx.Timeout(5, connect=15), follow_redirects=False)
    return True


def maintain_warm_connections():
    """Keep up to four recently used clients warm, without auth or model text."""
    if os.environ.get("NDT_EMBEDDING_WARMUP", "1") == "0":
        return
    import httpx
    with _provider_lock:
        recent = sorted(_transport_activity.items(), key=lambda item: item[1][1], reverse=True)
        clients = [(_transport_clients[key], endpoint) for key, (endpoint, used) in recent
                   if key in _transport_clients and time.monotonic() - used < 300][:4]
    for client, endpoint in clients:
        try:
            # HEAD never renews the activity window. Shutdown waits for this
            # bounded sweep before closing clients; no replay on failure.
            client.head(endpoint, timeout=httpx.Timeout(2, connect=5), follow_redirects=False)
        except Exception as exc:
            logger.warning("Knowledge keepwarm failed type=%s", type(exc).__name__)


def close_transport_clients():
    """Release only clients owned here, after request shutdown has completed."""
    with _provider_lock:
        clients = list(_transport_clients.items())
        _transport_clients.clear()
        _transport_activity.clear()
        for key, _ in clients:
            _provider_cache.pop(key, None)
    for _, client in clients:
        client.close()


def embed_documents_with_signature(texts: list[str]) -> tuple[list[list[float]], str]:
    """Embed documents in batches, falling back to deterministic local vectors."""

    config = _embedding_config()
    if config.enabled:
        try:
            provider = _provider()
            vectors: list[list[float]] = []
            for start in range(0, len(texts), config.batch_size):
                batch = provider.embed_documents(texts[start : start + config.batch_size])
                vectors.extend([list(map(float, vector)) for vector in batch])
            if len(vectors) != len(texts):
                raise ValueError("Embedding provider returned an unexpected vector count.")
            dimensions = {len(vector) for vector in vectors}
            if vectors and (0 in dimensions or len(dimensions) != 1):
                raise ValueError("Embedding provider returned empty or inconsistent vector dimensions.")
            return vectors, configured_embedding_signature()
        except Exception:
            logger.warning("Knowledge embedding provider failed; using the offline feature-hash fallback.", exc_info=True)

    return embed_texts_locally(texts), LOCAL_HASH_SIGNATURE


def embed_texts_locally(texts: list[str]) -> list[list[float]]:
    """Create deterministic offline vectors without touching a configured provider."""

    from deerflow.knowledge.vector_search import embed_text

    return [embed_text(text) for text in texts]


def embed_query_for_signature(text: str, signature: str) -> list[float] | None:
    """Embed a query only when it matches the vectors stored in the sidecar."""

    if signature == LOCAL_HASH_SIGNATURE:
        from deerflow.knowledge.vector_search import embed_text

        return embed_text(text)
    if signature != configured_embedding_signature():
        logger.warning("Knowledge embedding configuration changed; rebuild the knowledge index before semantic search.")
        return None
    try:
        return list(map(float, _provider().embed_query(text)))
    except Exception:
        logger.warning("Knowledge query embedding failed; semantic candidates are unavailable for this query.", exc_info=True)
        return None
