"""Session artifact baseline contract (no vector database involved)."""
import base64
from copy import deepcopy

import numpy as np
import pytest

from app.services import embedding, s3


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setattr(s3, '_DATA_DIR', tmp_path)
    monkeypatch.setattr(s3, 'load_json', s3._local_load_json)
    monkeypatch.setattr(s3, 'save_json', s3._local_save_json)
    monkeypatch.setattr(embedding, 'load_json', s3._local_load_json)
    monkeypatch.setattr(embedding, 'load_data', lambda _: [])
    monkeypatch.setattr(embedding, 'get_embeddings', lambda texts: [[1., 0.] for _ in texts])
    return tmp_path


def api():
    from app.services import known_baseline
    return known_baseline


def declare(insights):
    s3.save_json('sessions/t4/session.json', {'known_insights': insights})


def test_float32_artifact_roundtrip(store):
    kb = api()
    insights = [{'id': 'opaque/id', 'text': '사실'}]
    declare(insights)
    values = np.asarray([[.123456789, -.987654321]], dtype='<f4')
    kb.save_known_baseline('t4', insights, values)
    artifact = s3.load_json('sessions/t4/known_baseline.json')
    assert artifact['insights'] == insights
    assert artifact['dtype'] == '<f4'
    assert artifact['shape'] == [1, 2]
    assert np.array_equal(np.frombuffer(base64.b64decode(artifact['vectors']), dtype='<f4').reshape(1, 2), values)
    assert np.array_equal(kb.load_known_baseline('t4').vectors, values)


@pytest.mark.parametrize('change', [[{'id': 'a', 'text': 'changed'}], [{'id': 'b', 'text': 'old'}], []])
def test_declaration_change_without_reembedding_raises(store, change):
    kb = api()
    original = [{'id': 'a', 'text': 'old'}]
    declare(original)
    kb.save_known_baseline('t4', original, [[1., 0.]])
    declare(change)
    with pytest.raises(ValueError, match='fingerprint'):
        kb.max_sim_to_known([1., 0.], 't4')


def test_missing_artifact_raises_even_for_empty_declaration(store):
    declare([])
    with pytest.raises(ValueError, match='artifact'):
        api().max_sim_to_known([1., 0.], 't4')


def test_empty_declaration_zero(store):
    declare([])
    embedding._sync_known_insights('t4', [])
    assert api().max_sim_to_known([1., 0.], 't4') == 0.


@pytest.mark.parametrize('vector, expected', [([1., 0.], .6), ([-1., 0.], 0.), ([0., 0.], 0.), ([3., 4.], 1.)])
def test_cosine_maximum_clipped(store, vector, expected):
    kb = api()
    insights = [{'id': 'a', 'text': 'a'}, {'id': 'b', 'text': 'b'}]
    declare(insights)
    kb.save_known_baseline('t4', insights, [[3., 4.], [0., 1.]])
    result = kb.max_sim_to_known(vector, 't4')
    assert 0 <= result <= 1
    assert result == pytest.approx(expected)


def test_load_once_calculate_many_without_io(store, monkeypatch):
    kb = api()
    declare([{'id': 'a', 'text': 'a'}])
    embedding._sync_known_insights('t4', [{'id': 'a', 'text': 'a'}])
    baseline = kb.load_known_baseline('t4')
    def fail(*args):
        raise AssertionError('unexpected storage read')
    monkeypatch.setattr(s3, 'load_json', fail)
    assert [kb.similarity_to_known(v, baseline) for v in ([1., 0.], [-1., 0.])] == [1., 0.]


@pytest.mark.parametrize('session', [None, {}])
def test_unreadable_or_missing_declaration_never_changes_artifact(store, monkeypatch, session):
    kb = api()
    insights = [{'id': 'a', 'text': 'a'}]
    declare(insights)
    kb.save_known_baseline('t4', insights, [[1., 0.]])
    path = store / 'sessions/t4/known_baseline.json'
    before = path.read_bytes()
    monkeypatch.setattr(embedding, 'load_json', lambda _: session)
    embedding.run_embedding({'sid': 't4'})
    assert path.read_bytes() == before


def test_failed_embedding_preserves_artifact(store, monkeypatch):
    kb = api()
    insights = [{'id': 'a', 'text': 'a'}]
    declare(insights)
    kb.save_known_baseline('t4', insights, [[1., 0.]])
    before = deepcopy(s3.load_json('sessions/t4/known_baseline.json'))
    monkeypatch.setattr(embedding, 'get_embeddings', lambda _: [[0., 0.]])
    with pytest.raises(ValueError):
        embedding._sync_known_insights('t4', insights)
    assert s3.load_json('sessions/t4/known_baseline.json') == before


def test_baseline_only_step05_never_opens_pinecone(store, monkeypatch):
    from app.jobs.manager import job_manager
    from app.services import pinecone_svc
    declare([{'id': 'a', 'text': 'a'}])
    def fail(*args, **kwargs):
        raise AssertionError('baseline must not access Pinecone')
    monkeypatch.setattr(pinecone_svc, 'get_index', fail)
    embedding.run_embedding({'sid': 't4'})
    assert job_manager.get('embed', 't4')['status'] == 'done'
    assert api().max_sim_to_known([1., 0.], 't4') == 1.


@pytest.mark.parametrize('session', [None, {}])
def test_query_requires_readable_declaration(store, monkeypatch, session):
    kb = api()
    kb.save_known_baseline('t4', [], [])
    original = s3.load_json
    monkeypatch.setattr(s3, 'load_json', lambda key: session if key.endswith('/session.json') else original(key))
    with pytest.raises(ValueError, match='declaration'):
        kb.max_sim_to_known([1., 0.], 't4')


def test_fingerprint_is_canonical_but_text_sensitive(store):
    kb = api()
    a = [{'id': 'b', 'text': '둘'}, {'id': 'a', 'text': '하나'}]
    assert kb.declaration_fingerprint(a) == kb.declaration_fingerprint(list(reversed(a)))
    assert kb.declaration_fingerprint(a) != kb.declaration_fingerprint([*a[:1], {'id': 'a', 'text': '하나 '}])


@pytest.mark.parametrize('patch', [{'vectors': 'invalid!'}, {'shape': [2, 2]},
                                  {'dtype': '>f4'}, {'fingerprint': 'stale'}])
def test_corrupt_artifact_never_returns_zero(store, patch):
    kb = api()
    declare([{'id': 'a', 'text': 'a'}])
    kb.save_known_baseline('t4', [{'id': 'a', 'text': 'a'}], [[1., 0.]])
    artifact = s3.load_json('sessions/t4/known_baseline.json')
    s3.save_json('sessions/t4/known_baseline.json', {**artifact, **patch})
    with pytest.raises(ValueError):
        kb.max_sim_to_known([1., 0.], 't4')


def test_session_read_exception_preserves_artifact(store, monkeypatch):
    kb = api()
    kb.save_known_baseline('t4', [], [])
    path = store / 'sessions/t4/known_baseline.json'
    before = path.read_bytes()
    def fail(_):
        raise RuntimeError('storage unavailable')
    monkeypatch.setattr(embedding, 'load_json', fail)
    embedding.run_embedding({'sid': 't4'})
    assert path.read_bytes() == before


@pytest.mark.parametrize('field,value', [
    ('vectors', base64.b64encode(np.asarray([[0., 1.]], dtype='<f4').tobytes()).decode('ascii')),
    ('dtype', '>f4'),
    ('shape', [2, 1]),
])
def test_t4g_payload_tampering_raises(store, field, value):
    kb = api()
    insights = [{'id': 'a', 'text': 'a'}]
    declare(insights)
    kb.save_known_baseline('t4', insights, [[1., 0.]])
    assert kb.max_sim_to_known([1., 0.], 't4') == 1.
    artifact = s3.load_json('sessions/t4/known_baseline.json')
    artifact[field] = value
    s3.save_json('sessions/t4/known_baseline.json', artifact)
    with pytest.raises(ValueError, match='integrity'):
        kb.max_sim_to_known([1., 0.], 't4')


def test_t4g_legacy_artifact_without_integrity_raises(store):
    kb = api()
    declare([])
    kb.save_known_baseline('t4', [], [])
    artifact = s3.load_json('sessions/t4/known_baseline.json')
    artifact.pop('integrity', None)
    s3.save_json('sessions/t4/known_baseline.json', artifact)
    with pytest.raises(ValueError, match='integrity.*STEP 05'):
        kb.max_sim_to_known([1., 0.], 't4')


@pytest.mark.parametrize('vector', [[float('nan')], [float('inf')], [-float('inf')],
                                    1., [[1., 0.]], [], None, 'invalid'])
def test_t4g_empty_baseline_rejects_invalid_document(store, vector):
    kb = api()
    declare([])
    kb.save_known_baseline('t4', [], [])
    with pytest.raises(ValueError):
        kb.max_sim_to_known(vector, 't4')


def test_t4g_mixed_artifacts_rejected(store):
    kb = api()
    old = [{'id': 'a', 'text': 'old'}]
    new = [{'id': 'a', 'text': 'new'}]
    kb.save_known_baseline('t4', old, [[0., 1.]])
    old_artifact = s3.load_json('sessions/t4/known_baseline.json')
    declare(new)
    kb.save_known_baseline('t4', new, [[1., 0.]])
    new_artifact = s3.load_json('sessions/t4/known_baseline.json')
    # A partial overwrite leaves the new header with the old vector tail.
    new_artifact['vectors'] = old_artifact['vectors']
    s3.save_json('sessions/t4/known_baseline.json', new_artifact)
    with pytest.raises(ValueError, match='integrity'):
        kb.max_sim_to_known([1., 0.], 't4')


@pytest.mark.parametrize('change', ['id', 'text', 'order'])
def test_t4g_integrity_binds_declaration_even_with_matching_fingerprint(store, change):
    kb = api()
    insights = [{'id': 'a', 'text': 'first'}, {'id': 'b', 'text': 'second'}]
    declare(insights)
    kb.save_known_baseline('t4', insights, [[1., 0.], [0., 1.]])
    artifact = s3.load_json('sessions/t4/known_baseline.json')
    if change == 'order':
        artifact['insights'].reverse()
    else:
        artifact['insights'][0][change] = 'changed'
    artifact['fingerprint'] = kb.declaration_fingerprint(artifact['insights'])
    declare(artifact['insights'])
    s3.save_json('sessions/t4/known_baseline.json', artifact)
    with pytest.raises(ValueError, match='integrity'):
        kb.max_sim_to_known([1., 0.], 't4')


def test_t4g_session_order_change_preserves_freshness(store):
    kb = api()
    insights = [{'id': 'a', 'text': 'first'}, {'id': 'b', 'text': 'second'}]
    declare(insights)
    kb.save_known_baseline('t4', insights, [[1., 0.], [0., 1.]])
    declare(list(reversed(insights)))
    assert kb.max_sim_to_known([1., 0.], 't4') == 1.
