"""Model relation paths retain exact, independently authorized source spans."""
import json
from types import SimpleNamespace

import pytest

from app.ndt.kb.library_schemas import LibraryReference, LibrarySearch, Permissions, PolicyPatch
from test_ndt_library import activate, build, library, request


@pytest.fixture
def relation_model(monkeypatch):
    monkeypatch.setattr('app.ndt.kb.graph.model_signature', lambda parameters: ('synthetic', 'fixed'))

    def invoke(messages):
        triples = []
        for block in json.loads(messages[-1].content):
            for subject, predicate, target in [('标定方法', '采用', '激振锤'), ('激振锤', '嵌设', '钢珠'), ('钢珠', '具有', '直径')]:
                quote = subject + predicate + target + '。'
                if quote in block['text']:
                    triples.append(dict(anchor=block['anchor'], subject=subject, predicate=predicate, object=target, quote=quote))
        return SimpleNamespace(content=json.dumps({'triples': triples}, ensure_ascii=False), usage_metadata=None)

    monkeypatch.setattr('app.ndt.kb.graph.create_chat_model', lambda *args, **kwargs: SimpleNamespace(invoke=invoke))


def test_same_source_entity_path_grants_exact_step_excerpts(library, relation_model):  # noqa: F811
    generation = build(library, request(library, '标定方法采用激振锤。\n\n激振锤嵌设钢珠。\n\n钢珠具有直径。',
        method='graph', parameters={'graph_extraction': 'model'}))
    activate(library, generation)
    query = LibrarySearch(query='标定方法', strategy='graph', graph_depth=2)
    result = library.search(query, purpose='external_model')
    path = result['results'][0]['citation_path']
    assert [edge['object'] for edge in path] == ['激振锤', '钢珠']
    assert all(edge['kind'] == 'entity_relation' and edge['quote'] == '' for edge in path)
    assert all(edge['source'] == edge['target'] for edge in path)
    for edge in path:
        evidence = library.read(LibraryReference.model_validate(edge['source']), purpose='external_model')
        assert evidence['content'] == edge['subject'] + edge['predicate'] + edge['object'] + '。'
    assert any('深度上限' in warning for warning in result['warnings'])
    assert library.search(query.model_copy(update={'graph_depth': 0}))['results'][0]['citation_path'] == []
    display = library.search(query, purpose='display')
    assert display['results'][0]['citation_path'][0]['quote'] == '标定方法采用激振锤。'
    reverse = library.search(query.model_copy(update={'query': '直径'}))['results'][0]['citation_path']
    assert [(edge['subject'], edge['object'], edge['traversal']) for edge in reverse] == [
        ('钢珠', '直径', 'reverse'), ('激振锤', '钢珠', 'reverse')]
    reference = LibraryReference.model_validate(path[0]['source'])
    changed = reference.model_copy(update={'context_end': reference.context_end + 1})
    with pytest.raises(PermissionError):
        library.read(changed, purpose='external_model')


def test_cross_source_paths_obey_document_filter_and_live_permissions(library, relation_model):  # noqa: F811
    body = request(library, '标定方法采用激振锤。', method='graph', parameters={'graph_extraction': 'model'})
    other = request(library, '激振锤嵌设钢珠。', method='graph', parameters={'graph_extraction': 'model'})
    other.files[0].independent = True
    body.files += other.files
    generation = build(library, body)
    activate(library, generation)
    query = LibrarySearch(query='标定方法', strategy='graph', graph_depth=2)
    result = library.search(query)
    chain = next(hit['citation_path'] for hit in result['results'] if len(hit['citation_path']) == 2)
    first, second = chain[0]['source']['document_id'], chain[1]['source']['document_id']
    assert first != second
    filtered = library.search(query.model_copy(update={'document_ids': [first]}))
    assert all(len(hit['citation_path']) <= 1 for hit in filtered['results'])
    library.policy(second, PolicyPatch(permissions=Permissions(authorization_source='revoked', snippets=False), expected_version=1), 'revoke-path')
    assert all(len(hit['citation_path']) <= 1 for hit in library.search(query)['results'])
    with pytest.raises(PermissionError):
        library.read(LibraryReference.model_validate(chain[1]['source']), purpose='snippets')
