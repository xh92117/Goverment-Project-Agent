"""Transport phase attribution and scoped sharing of in-flight query vectors."""
import json
import threading
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
import pytest

from app.ndt.kb import enhancements
from deerflow.knowledge import embeddings
from test_embedding_management import setup  # noqa: F401
from deerflow.config.knowledge_retrieval_config import KnowledgeEmbeddingConfig


def test_keepwarm_is_bounded_expires_and_never_retries_or_logs_secrets(monkeypatch, caplog):
    clients = {str(i): Mock() for i in range(6)}
    activity = {str(i): (f"https://provider{i}.test/v1", float(i)) for i in range(6)}
    monkeypatch.setattr(embeddings, '_transport_clients', clients)
    monkeypatch.setattr(embeddings, '_transport_activity', activity)
    monkeypatch.setattr(embeddings, 'time', SimpleNamespace(monotonic=lambda: 10))
    clients['5'].head.side_effect = OSError('SECRET-MUST-NOT-LOG')
    embeddings.maintain_warm_connections()
    assert sum(c.head.call_count for c in clients.values()) == 4
    assert clients['0'].head.call_count == clients['1'].head.call_count == 0
    assert activity['5'][1] == 5  # A maintenance probe cannot extend its own lifetime.
    assert 'SECRET-MUST-NOT-LOG' not in caplog.text
    for i in ('2', '3', '4', '5'):
        assert clients[i].head.call_args.args == (activity[i][0],)
        assert clients[i].head.call_args.kwargs['follow_redirects'] is False
        assert clients[i].head.call_args.kwargs['timeout'].connect == 5
    monkeypatch.setattr(embeddings, 'time', SimpleNamespace(monotonic=lambda: 305))
    embeddings.maintain_warm_connections()
    assert sum(c.head.call_count for c in clients.values()) == 4
    monkeypatch.setattr(embeddings, 'time', SimpleNamespace(monotonic=lambda: 10))
    monkeypatch.setenv('NDT_EMBEDDING_WARMUP', '0')
    embeddings.maintain_warm_connections()
    assert sum(c.head.call_count for c in clients.values()) == 4


def test_owned_http2_client_can_use_http1_and_reports_real_transport(monkeypatch):
    monkeypatch.setattr(embeddings, '_provider_cache', {})
    monkeypatch.setattr(embeddings, '_transport_clients', {})
    monkeypatch.setenv('NDT_EMBEDDING_HTTP2', '1')
    received = []
    class Handler(BaseHTTPRequestHandler):
        protocol_version = 'HTTP/1.1'
        def do_POST(self):
            received.append(json.loads(self.rfile.read(int(self.headers['Content-Length']))))
            body = json.dumps({'data': [{'embedding': [1, 0], 'index': 0, 'object': 'embedding'}],
                               'model': 'test', 'usage': {'prompt_tokens': 1, 'total_tokens': 1}}).encode()
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        def log_message(self, *args): pass
    with ThreadingHTTPServer(('127.0.0.1', 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            config = KnowledgeEmbeddingConfig(enabled=True, model='test', dimensions=2, max_retries=0,
                check_embedding_ctx_length=False, api_key='test-only', base_url=f'http://127.0.0.1:{server.server_port}/v1')
            metrics = {}
            with embeddings.using_config(config), embeddings.transport_timing(metrics):
                assert embeddings._provider().embed_query('test') == [1, 0]
            assert len(received) == 1 and received[0]['input'] == ['test']
            assert metrics['embedding_http_version'] == 1 and metrics['embedding_http_requests'] == 1
            assert metrics['embedding_connections'] == 1 and metrics['embedding_transport_observed']
            assert metrics['embedding_response_wait_ms'] > 0 and metrics['embedding_tls_ms'] == 0
        finally:
            embeddings.close_transport_clients()
            server.shutdown()
            thread.join(timeout=3)


def test_trace_separates_connection_tls_wait_read_and_ignores_sensitive_info(monkeypatch):
    ticks = iter([0, .02, .02, 7.02, 7.02, 7.03, 7.03, 7.43, 7.43, 7.44])
    monkeypatch.setattr(embeddings, 'time', SimpleNamespace(perf_counter=lambda: next(ticks)))
    request = httpx.Request('POST', 'https://provider.test/secret', headers={'Authorization': 'Bearer secret'})
    metrics = {}
    with embeddings.transport_timing(metrics):
        embeddings._trace_embedding_request(request)
        for phase in ('connection.connect_tcp', 'connection.start_tls', 'http11.send_request_body',
                      'http11.receive_response_headers', 'http11.receive_response_body'):
            request.extensions['trace'](phase + '.started', {'secret': 'must-not-read'})
            request.extensions['trace'](phase + '.complete', {'secret': 'must-not-read'})
    assert metrics['embedding_connect_ms'] == 20 and metrics['embedding_tls_ms'] == 7000
    assert metrics['embedding_response_wait_ms'] == 400 and metrics['embedding_read_ms'] == 10
    assert metrics['embedding_http_requests'] == metrics['embedding_connections'] == 1
    assert metrics['embedding_transport_observed'] and 'secret' not in json.dumps(metrics)
    outside = httpx.Request('GET', 'https://provider.test')
    embeddings._trace_embedding_request(outside)
    assert 'trace' not in outside.extensions


def test_trace_failure_custom_trace_and_nested_scope(monkeypatch):
    monkeypatch.setattr(embeddings, 'time', SimpleNamespace(perf_counter=lambda: 1))
    outer, inner = {}, {}
    with embeddings.transport_timing(outer):
        with embeddings.transport_timing(inner):
            request = httpx.Request('POST', 'https://provider.test')
            embeddings._trace_embedding_request(request)
            request.extensions['trace']('connection.start_tls.started', {})
            request.extensions['trace']('connection.start_tls.failed', {'exception': RuntimeError('secret')})
        original = Mock()
        custom = httpx.Request('POST', 'https://provider.test', extensions={'trace': original})
        embeddings._trace_embedding_request(custom)
        assert custom.extensions['trace'] is original
    assert inner['embedding_transport_errors'] == 1
    assert outer['embedding_transport_observed'] is False and outer['embedding_http_requests'] == 0


@pytest.mark.parametrize('failure', [False, True])
def test_concurrent_identical_queries_share_one_attempt_and_cleanup(setup, monkeypatch, failure):
    library, _, _ = setup
    monkeypatch.setattr(enhancements, '_query_vectors', __import__('collections').OrderedDict())
    monkeypatch.setattr(enhancements, '_query_inflight', {})
    monkeypatch.delenv('NDT_QUERY_EMBEDDING_CACHE', raising=False)
    joined, lock, count = threading.Event(), threading.Lock(), [0]
    class ObservedFuture(Future):
        def result(self, timeout=None):
            with lock:
                count[0] += 1
                if count[0] == 3: joined.set()
            return super().result(timeout=5)
    monkeypatch.setattr(enhancements, 'Future', ObservedFuture)
    def embed(text):
        assert joined.wait(4), 'followers did not share the in-flight call'
        if failure: raise RuntimeError('provider failed')
        return [1, 0]
    method = Mock(side_effect=embed)
    monkeypatch.setattr(embeddings, '_provider', lambda: SimpleNamespace(embed_query=method))
    barrier = threading.Barrier(4)
    def run(_):
        metrics = {'embedding_calls': 0}
        barrier.wait(timeout=5)
        try: value = enhancements._query_vector(library, Path('generation'), 'same', metrics)
        except RuntimeError: value = 'failed'
        return value, metrics
    with ThreadPoolExecutor(max_workers=4) as pool: results = list(pool.map(run, range(4)))
    assert method.call_count == 1 and sum(m['embedding_calls'] for _, m in results) == 1
    assert sum(m.get('embedding_shared', False) for _, m in results) == 3
    assert not enhancements._query_inflight
    if failure:
        assert all(v == 'failed' for v, _ in results) and not enhancements._query_vectors
        method.side_effect = None; method.return_value = [1, 0]
        assert enhancements._query_vector(library, Path('generation'), 'same', {'embedding_calls': 0}) == [1, 0]
        assert method.call_count == 2  # Next explicit request may try; no hidden retry.
    else:
        assert all(v == [1, 0] for v, _ in results)
        results[0][0][0] = 99
        assert results[1][0] == [1, 0]


@pytest.mark.parametrize('boundary', ['owner', 'generation', 'disabled', 'capacity'])
def test_unrelated_or_disabled_requests_are_not_joined(setup, monkeypatch, boundary):
    library, _, _ = setup
    monkeypatch.setattr(enhancements, '_query_vectors', __import__('collections').OrderedDict())
    monkeypatch.setattr(enhancements, '_query_inflight', {})
    monkeypatch.setenv('NDT_QUERY_EMBEDDING_CACHE', '0' if boundary == 'disabled' else '1')
    if boundary == 'capacity': monkeypatch.setattr(enhancements, '_QUERY_CACHE_LIMIT', 0)
    barrier = threading.Barrier(2)
    def embed(text):
        barrier.wait(timeout=3)
        return [1, 0]
    method = Mock(side_effect=embed)
    monkeypatch.setattr(embeddings, '_provider', lambda: SimpleNamespace(embed_query=method))
    def run(index):
        scoped = SimpleNamespace(root=library.root, scope=library.scope,
                                 owner=f'owner-{index}' if boundary == 'owner' else library.owner)
        generation = Path(str(index) if boundary == 'generation' else 'same')
        return enhancements._query_vector(scoped, generation, 'same', {'embedding_calls': 0})
    with ThreadPoolExecutor(max_workers=2) as pool: results = list(pool.map(run, range(2)))
    assert results == [[1, 0], [1, 0]] and method.call_count == 2
    assert not enhancements._query_inflight
