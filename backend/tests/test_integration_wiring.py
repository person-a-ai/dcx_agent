"""P0/Lane B wiring, using the SDK-validating behavioral index."""
from copy import deepcopy

import pytest

from app.services import evidence, known_baseline, pinecone_svc, s3
from tests.test_embedding_meta import FakeIndex

SCOPE = dict(cluster_id='CL0', persona_id='P0', context_id='C0')


class ValuesIndex(FakeIndex):
    """Extend the shared double only with query value projection and lag."""
    def __init__(self, lag=0, fail_update=False):
        super().__init__()
        self.lag = lag
        self.fail_update = fail_update
        self.queries = []

    def update(self, *args, **kwargs):
        if self.fail_update:
            raise RuntimeError('update unavailable')
        return super().update(*args, **kwargs)

    def query(self, *, include_values=False, **kwargs):
        self.queries.append(dict(include_values=include_values, **deepcopy(kwargs)))
        result = super().query(**kwargs)
        if self.lag:
            self.lag -= 1
            result.matches = []
        for match in result.matches:
            match.values = (deepcopy(self.namespaces[kwargs.get('namespace', '')][match.id]['values'])
                            if include_values else [])
        return result


@pytest.fixture
def wired(monkeypatch, tmp_path):
    index = ValuesIndex()
    index.upsert([
        dict(id='d1', values=[1., 0.], metadata=dict(doc_id='d1', desc='first', band='edge')),
        dict(id='d2', values=[0.6, 0.8], metadata=dict(doc_id='d2', desc='second', **SCOPE)),
        dict(id='foreign', values=[1., 0.], metadata=dict(doc_id='foreign', **{**SCOPE, 'context_id': 'other'})),
    ])
    monkeypatch.setattr(pinecone_svc, 'get_index', lambda sid: index)
    monkeypatch.setattr(pinecone_svc, 'get_embeddings', lambda texts: [[1., 0.] for _ in texts])
    monkeypatch.setattr(s3, '_DATA_DIR', tmp_path)
    monkeypatch.setattr(s3, 'save_json', s3._local_save_json)
    monkeypatch.setattr(s3, 'load_json', s3._local_load_json)
    insights = [dict(id='ki1', text='known')]
    s3.save_json('sessions/s/session.json', dict(known_insights=insights))
    known_baseline.save_known_baseline('s', insights, [[1., 0.]])
    return index


def test_new_routers_registered():
    from app.main import app
    from app.routers import evidence, cam, insight
    registered = {(path, method.upper()) for path, operations in app.openapi()['paths'].items()
                  for method in operations}
    for router in (evidence.router, cam.router, insight.router):
        expected = {(r.path, method) for r in router.routes for method in r.methods}
        assert expected
        assert expected <= registered


def test_context_mapping_visible_and_preserves_data(wired):
    before = deepcopy(wired.fetch(['d1'])['vectors']['d1'])
    wired.lag = 2
    pinecone_svc.update_context_mappings('s', [dict(doc_id='d1', **SCOPE)])
    after = wired.fetch(['d1'])['vectors']['d1']
    assert after['values'] == before['values']
    assert after['metadata'] == {**before['metadata'], **SCOPE}
    hits = wired.query(vector=[1., 0.], top_k=10, include_metadata=True,
                       filter={k: {'$eq': v} for k, v in SCOPE.items()}).matches
    assert {hit.id for hit in hits} == {'d1', 'd2'}
    assert len(wired.queries) >= 4


def test_filters_search_scores_each_document_with_one_baseline(wired, monkeypatch):
    wired.update('d1', SCOPE)
    original = known_baseline.load_known_baseline
    loads = []
    def load(sid):
        loads.append(sid)
        return original(sid)
    monkeypatch.setattr(known_baseline, 'load_known_baseline', load)
    hits = pinecone_svc.search_similar('s', 'query', top_k=10, filters=SCOPE)
    assert [h['doc_id'] for h in hits] == ['d1', 'd2']
    assert [h['max_sim_to_known'] for h in hits] == pytest.approx([1., .6])
    assert loads == ['s']
    assert wired.queries[-1]['include_values'] is True
    assert [h['combo_rarity'] for h in hits] == [1., 1.]


def test_empty_context_mappings_needs_no_index(monkeypatch):
    def unexpected(*args):
        pytest.fail('empty mappings must not access Pinecone')
    monkeypatch.setattr(pinecone_svc, 'get_index', unexpected)
    pinecone_svc.update_context_mappings('s', [])


def test_missing_documents_raise(wired):
    with pytest.raises(ValueError, match='missing'):
        pinecone_svc.update_context_mappings('s', [dict(doc_id='missing', **SCOPE)])


def test_failed_update_raises(wired):
    wired.fail_update = True
    with pytest.raises(RuntimeError, match='update unavailable'):
        pinecone_svc.update_context_mappings('s', [dict(doc_id='d1', **SCOPE)])


def test_invisible_mapping_raises(wired, monkeypatch):
    monkeypatch.setattr(pinecone_svc, '_MAPPING_VISIBILITY_ATTEMPTS', 2)
    monkeypatch.setattr(pinecone_svc, '_MAPPING_VISIBILITY_DELAY', 0)
    wired.lag = 100
    with pytest.raises(RuntimeError, match='visible'):
        pinecone_svc.update_context_mappings('s', [dict(doc_id='d1', **SCOPE)])


@pytest.mark.parametrize('key', list(SCOPE))
def test_invalid_mapping_rejected_before_any_update(wired, key):
    before = deepcopy(wired.namespaces)
    with pytest.raises(ValueError, match=key):
        pinecone_svc.update_context_mappings('s', [dict(doc_id='d1', **SCOPE),
            dict(doc_id='d2', **{**SCOPE, key: None})])
    assert wired.namespaces == before


def test_conflicting_mapping_rejected(wired):
    with pytest.raises(ValueError, match='Conflicting'):
        pinecone_svc.update_context_mappings('s', [dict(doc_id='d1', **SCOPE),
            dict(doc_id='d1', **{**SCOPE, 'context_id': 'other'})])


def test_unfiltered_and_legacy_keyword_search_stay_light(wired, monkeypatch):
    def unexpected(*args):
        pytest.fail('legacy retrieval must not load baseline')
    monkeypatch.setattr(known_baseline, 'load_known_baseline', unexpected)
    for kwargs, count in [({'top_k': 5}, 3), ({'filters': {}}, 3), (SCOPE, 1)]:
        hits = pinecone_svc.search_similar('s', 'query', **kwargs)
        assert len(hits) == count
        assert all('combo_rarity' not in hit for hit in hits)
    assert not any(q['include_values'] for q in wired.queries)


def test_empty_known_baseline_scores_zero(wired):
    s3.save_json('sessions/s/session.json', dict(known_insights=[]))
    known_baseline.save_known_baseline('s', [], [])
    assert pinecone_svc.search_similar('s', 'query', filters=SCOPE)[0]['max_sim_to_known'] == 0.


@pytest.mark.parametrize('state', ['missing', 'stale'])
def test_bad_baseline_propagates_to_evidence_but_not_chat(wired, state):
    if state == 'missing':
        s3._local_path('sessions/s/known_baseline.json').unlink()
    else:
        s3.save_json('sessions/s/session.json', dict(known_insights=[]))
    with pytest.raises(evidence.RetrievalUnavailable) as exc:
        evidence.scoped_search('s', 'query', SCOPE)
    assert isinstance(exc.value.__cause__, ValueError)
    assert len(pinecone_svc.search_similar('s', 'query', top_k=5)) == 3


def test_missing_index_rejected_for_evidence(monkeypatch):
    monkeypatch.setattr(pinecone_svc, 'get_index', lambda sid: None)
    with pytest.raises(evidence.RetrievalUnavailable):
        evidence.scoped_search('s', 'query', SCOPE)
    assert pinecone_svc.search_similar('s', 'query') == []


def test_combo_rarity_allows_evidence_package(wired):
    wired.update('d2', {'dims': list(evidence.DIMENSIONS)})
    package = evidence.build_package(sid='s',
        persona=dict(persona_id='P0', cluster_id='CL0', doc_ids=['d1', 'd2']),
        cluster=dict(cluster_id='CL0', documents=[
            dict(doc_id='d1', dist_centroid=0., band='core'),
            dict(doc_id='d2', dist_centroid=.3, band='edge')]),
        records=[dict(doc_id='d1', text='centroid'), dict(doc_id='d2', text='second')],
        actions=[dict(action_id='A0', context_id='C0', sentence='query')],
        known_insights=[dict(id='ki1', text='known')])

    row, = package['evidence']
    assert row['doc_id'] == 'd2'
    assert row['combo_rarity'] == row['rarity'] == 0.0
    assert row['quality'] == pytest.approx(row['relevance'] * (1 - .5 * .6))


def test_all_mappings_visible_in_distinct_scopes(wired):
    other = {**SCOPE, 'context_id': 'C1'}
    pinecone_svc.update_context_mappings('s', [dict(doc_id='d1', **SCOPE), dict(doc_id='d2', **other)])
    assert [h['doc_id'] for h in evidence.scoped_search('s', 'query', SCOPE)] == ['d1']
    assert [h['doc_id'] for h in evidence.scoped_search('s', 'query', other)] == ['d2']


@pytest.mark.parametrize('filters,keywords', [
    ({'unknown': 'x'}, {}), ({'context_id': None}, {}),
    (SCOPE, {'context_id': 'conflict'}),
])
def test_invalid_filters_do_not_broaden_search(wired, filters, keywords):
    with pytest.raises(ValueError):
        pinecone_svc.search_similar('s', 'query', filters=filters, **keywords)
    assert not wired.queries


def test_search_backend_failure_propagates_for_evidence(wired, monkeypatch):
    def fail(*args, **kwargs):
        raise RuntimeError('query unavailable')
    monkeypatch.setattr(wired, 'query', fail)
    with pytest.raises(evidence.RetrievalUnavailable) as exc:
        evidence.scoped_search('s', 'query', SCOPE)
    assert str(exc.value.__cause__) == 'query unavailable'
    assert pinecone_svc.search_similar('s', 'query') == []


@pytest.mark.parametrize('metadata,expected', [
    ([{'kw': 'Alpha beta'}, {'kw': 'alpha beta'}], [0., 0.]),
    ([{'kw': 'Alpha beta'}, {'kw': 'gamma delta'}], [1., 1.]),
    ([{'kw': 'alpha beta'}, {'kw': 'alpha'}, {'kw': 'gamma'}], [.75, .75, 1.]),
    ([{'kw': 'alpha'}], [0.]),
    ([{}, {}], [0., 0.]),
    ([{'kw': None, 'title': '', 'desc': 'a ! 가'}, {'kw': 'alpha'}], [0., 1.]),
    ([{'kw': 'ALPHA,beta', 'title': '한국어_test', 'desc': 'gamma! a 가'},
      {'kw': ['alpha', 'BETA'], 'title': '한국어 test gamma'}], [0., 0.]),
    ([{'body': 'ignored words'}, {'body': 'other words'}], [0., 0.]),
    ([], []),
])
def test_provisional_combo_rarity_formula(metadata, expected):
    before = deepcopy(metadata)
    actual = pinecone_svc.provisional_combo_rarities(metadata)
    assert actual == pytest.approx(expected)
    assert all(0. <= value <= 1. for value in actual)
    assert pinecone_svc.provisional_combo_rarities(metadata) == actual
    assert metadata == before


@pytest.mark.parametrize('metadata,expected', [
    ({'desc': 'first'}, [0., 0.]),
    ({'desc': 'unrelated'}, [1., 1.]),
    ({'desc': '', 'kw': None}, [1., 0.]),
])
def test_scoped_combo_rarity_uses_returned_hits(wired, metadata, expected):
    wired.update('d1', SCOPE)
    wired.update('d2', metadata)
    hits = pinecone_svc.search_similar('s', 'query', filters=SCOPE)
    assert [h['doc_id'] for h in hits] == ['d1', 'd2']
    assert [h['combo_rarity'] for h in hits] == expected
    assert pinecone_svc.search_similar('s', 'query', filters=SCOPE) == hits
    singleton = pinecone_svc.search_similar('s', 'query', top_k=1, filters=SCOPE)
    assert singleton[0]['combo_rarity'] == 0.
