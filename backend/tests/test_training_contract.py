"""STEP 06 contracts: fixed probabilities, local storage, no model training."""
import ast
import inspect
import json

import numpy as np
import pytest

from app.services import s3, training


def conformal():
    from app.services import conformal
    return conformal


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setattr(s3, '_DATA_DIR', tmp_path)
    for name in ('load_json', 'load_data', 'save_json', 'save_jsonl'):
        monkeypatch.setattr(training, name, getattr(s3, '_local_' + name), raising=False)
    return tmp_path


def seed(n=45):
    from app.services.registry import start_session
    start_session('t5')
    labeled = [dict(doc_id=f'd{i}', body=f'calibration sample text {i}', label=i % 2,
                    reviewed_by='reviewer') for i in range(n)]
    s3.save_json('sessions/t5/session.json', {'labeledData': labeled})
    records = [dict(doc_id='positive', body='positive document with enough text'),
               dict(doc_id='negative', body='negative document with enough text'),
               dict(doc_id='uncertain', body='uncertain document with enough text'), labeled[0]]
    s3.save_jsonl('preprocessed/t5/data.jsonl', records)
    return labeled, records


def stub_models(monkeypatch):
    calls = []
    def fit(sid, texts, labels):
        calls.extend(texts)
        def predict(texts):
            return np.array([.99 if t.startswith('positive') else .01 if t.startswith('negative')
                             else .5 if t.startswith('uncertain') else
                             .9 if int(t.split()[-1]) % 2 else .1 for t in texts])
        return predict, {'LR': .8, 'RF': .9, 'GB': .85}, ['LogisticRegression', 'RandomForest', 'GradientBoosting']
    monkeypatch.setattr(training, '_train_sklearn', fit)
    monkeypatch.setattr(training, '_train_tensorflow', fit)
    return calls


def test_quantile_deterministic_monotone_and_order_statistic():
    c = conformal()
    p = [1 - i / 100 for i in range(1, 100)]
    a = c.calibrate(p, [1] * 99, .03)
    assert a == c.calibrate(p, [1] * 99, .03)
    assert a['escalate_threshold'] == pytest.approx(.97)
    assert a['calibration']['quantile'] == pytest.approx(97 / 99)
    assert a['escalate_threshold'] > c.calibrate(p, [1] * 99, .1)['escalate_threshold']


def test_prediction_sets_boundary_ties_and_empty():
    c = conformal()
    assert c.prediction_set(.75, .25) == [1]
    assert c.prediction_set(.5, .5) == [0, 1]
    assert c.prediction_set(.5, .2) == []
    assert c.calibrate([.8] * 40, [1] * 40, alpha=.03)['escalate_threshold'] == pytest.approx(.2)


@pytest.mark.parametrize('calibration_probability', [.9, .3])
@pytest.mark.parametrize('pending_probability', [.6, .4])
def test_pending_records_are_only_in_review_queue(
        store, monkeypatch, calibration_probability, pending_probability):
    _, records = seed()
    records[2]['doc_id'] = 'needs-review'
    s3.save_jsonl('preprocessed/t5/data.jsonl', records)

    def fit(sid, texts, labels):
        def predict(texts):
            return np.array([
                .99 if t.startswith('positive') else
                .01 if t.startswith('negative') else
                pending_probability if t.startswith('uncertain') else
                calibration_probability if int(t.split()[-1]) % 2 else
                1 - calibration_probability for t in texts])
        return predict, {}, ['stub']

    monkeypatch.setattr(training, '_train_sklearn', fit)
    monkeypatch.setattr(training, '_train_tensorflow', fit)
    training.train_models({'sid': 't5'}, alpha=.03)
    status = training.job_manager.get('train', 't5')
    assert status['status'] == 'done', status
    directory = store / 'classified/t5'

    def read_output(name):
        return [json.loads(line) for line in
                next(directory.glob(f'{name}_*.jsonl')).read_text().splitlines()]

    relevant = read_output('relevant')
    irrelevant = read_output('irrelevant')
    assert all(r['decision'] in ('auto', 'human') for r in relevant), relevant
    assert all(r['decision'] in ('auto', 'human') for r in irrelevant), irrelevant
    pending = read_output('escalated')
    assert len(relevant) + len(irrelevant) + len(pending) == len(records)
    assert sorted(r['doc_id'] for r in relevant + irrelevant + pending) == sorted(
        r['doc_id'] for r in records)
    assert len(pending) == 1
    assert pending[0] == dict(
        records[2], decision='escalated',
        label='relevant' if pending_probability > .5 else 'irrelevant',
        label_status='provisional', reviewed_by=None,
        relevance_score=pending_probability)
    assert all(r['label_status'] == 'confirmed' for r in relevant + irrelevant)
    run = json.loads(next(directory.glob('run_*.json')).read_text())
    assert run['counts'] == dict(total=4, auto=2, human=1, escalated=1,
                                 relevant=len(relevant), irrelevant=len(irrelevant))
    assert all(status[key] == value for key, value in run['counts'].items())
    assert run['review_queue_key'] == status['review_queue_key']
    assert store / status['review_queue_key'] == next(directory.glob('escalated_*.jsonl'))


@pytest.mark.parametrize('alpha', [0, 1, -.1, float('nan'), float('inf')])
def test_invalid_alpha(alpha):
    with pytest.raises(ValueError, match='alpha'):
        conformal().calibrate([.8], [1], alpha)


@pytest.mark.parametrize('pending_count', [0, 2])
def test_empty_confirmed_outputs_or_empty_queue(store, monkeypatch, pending_count):
    seed()
    stub_models(monkeypatch)
    records = [dict(doc_id=f'only-{i}', body=body) for i, body in enumerate(
        ['uncertain first document with enough text', 'uncertain second document with enough text'] if pending_count else
        ['positive first document with enough text', 'negative second document with enough text'])]
    s3.save_jsonl('preprocessed/t5/data.jsonl', records)
    training.train_models({'sid': 't5'}, alpha=.03)
    status = training.job_manager.get('train', 't5')
    assert status['status'] == 'done', status
    directory = store / 'classified/t5'
    run = json.loads(next(directory.glob('run_*.json')).read_text())
    outputs = {name: [json.loads(line) for line in
                     next(directory.glob(f'{name}_*.jsonl')).read_text().splitlines()]
               for name in ('relevant', 'irrelevant', 'escalated')}
    assert sum(map(len, outputs.values())) == len(records)
    for name, rows in outputs.items():
        assert run['counts'][name] == status[name] == len(rows)
        assert all(r['decision'] == 'escalated' if name == 'escalated' else
                   r['decision'] in ('auto', 'human') for r in rows)
    assert status['escalated'] == pending_count
    assert (store / status['review_queue_key']).exists()


@pytest.mark.parametrize('n, sufficient', [(0, False), (32, False), (33, True)])
def test_sample_size_does_not_verify_guarantee_assumptions(n, sufficient):
    metadata = conformal().calibration_requirements(n, alpha=.03)
    assert metadata['sample_size_sufficient'] is sufficient
    assert metadata['guarantee_assumptions_verified'] is False
    assert 'guarantee_available' not in metadata


def test_output_contract_and_disjoint_calibration(store, monkeypatch):
    labeled, records = seed()
    fitted = stub_models(monkeypatch)
    training.train_models({'sid': 't5'}, alpha=.03)
    status = training.job_manager.get('train', 't5')
    assert status['status'] == 'done', status
    directory = store / 'classified/t5'
    run = json.loads(next(directory.glob('run_*.json')).read_text())
    assert {'alpha', 'escalate_threshold', 'calibration', 'ensemble', 'counts'} <= run.keys()
    assert run['alpha'] == .03
    assert run['calibration']['n'] == 40
    assert len(fitted) == 5
    assert not set(fitted) & {d['body'] for d in labeled if d['doc_id'] in run['calibration']['doc_ids']}
    output = s3.load_data('classified/t5/')
    output = [r for r in output if 'doc_id' in r]
    assert len(output) == len(records)
    by_id = {r['doc_id']: r for r in output}
    for row in output:
        assert {'decision', 'label', 'reviewed_by', 'relevance_score'} <= row.keys()
    assert by_id['positive']['decision'] == by_id['negative']['decision'] == 'auto'
    assert by_id['positive']['label'] == 'relevant'
    assert by_id['negative']['label'] == 'irrelevant'
    assert by_id['negative']['relevance_score'] == .01
    assert by_id['uncertain']['decision'] == 'escalated'
    assert by_id['positive']['reviewed_by'] is None
    assert by_id['d0']['decision'] == 'human'
    assert by_id['d0']['reviewed_by'] == 'reviewer'
    counts = run['counts']
    assert counts['total'] == counts['auto'] + counts['escalated'] + counts['human'] == 4
    assert counts['total'] == counts['relevant'] + counts['irrelevant'] + counts['escalated']
    assert run['calibration']['sample_size_sufficient'] is True
    assert run['calibration']['guarantee_assumptions_verified'] is False
    assert 'guarantee_available' not in run['calibration']
    assert run['ensemble']['scores'] == status['scores']
    assert run['ensemble']['models'] == status['models']


def test_insufficient_calibration_stops_explicitly(store, monkeypatch):
    seed(10)
    fitted = stub_models(monkeypatch)
    training.train_models({'sid': 't5'}, alpha=.03)
    status = training.job_manager.get('train', 't5')
    assert status['status'] == 'error'
    assert status['calibration']['status'] == 'insufficient'
    assert status['calibration']['sample_size_sufficient'] is False
    assert status['calibration']['guarantee_assumptions_verified'] is False
    assert 'guarantee_available' not in status['calibration']
    run = json.loads(next((store / 'classified/t5').glob('run_*.json')).read_text())
    assert run['escalate_threshold'] is None
    assert run['calibration']['action'] == 'stopped'
    assert run['counts']['total'] == 0
    assert not fitted
    assert not list((store / 'classified/t5').glob('*.jsonl'))


def test_threshold_config_rejected(store, monkeypatch):
    seed()
    fitted = stub_models(monkeypatch)
    training.train_models({'sid': 't5', 'escalate_threshold': .9}, alpha=.03)
    status = training.job_manager.get('train', 't5')
    assert status['status'] == 'error'
    assert 'escalate_threshold' in status['error']
    assert not fitted


def test_request_does_not_expose_threshold():
    from app.models.schemas import TrainRequest
    assert 'escalate_threshold' not in TrainRequest.model_fields
    assert 'escalate_threshold' not in TrainRequest(sid='t5', escalate_threshold=.9).model_dump()


def test_no_magic_acceptance_cutoff():
    tree = ast.parse(inspect.getsource(training))
    comparisons = [node for node in ast.walk(tree) if isinstance(node, ast.Compare)]
    assert not any(isinstance(n, ast.Constant) and n.value == .5
                   for comparison in comparisons for n in ast.walk(comparison))


def test_missing_doc_id_rejected(store, monkeypatch):
    seed()
    s3.save_jsonl('preprocessed/t5/data.jsonl', [{'body': 'positive'}])
    stub_models(monkeypatch)
    training.train_models({'sid': 't5'}, alpha=.03)
    assert 'doc_id' in training.job_manager.get('train', 't5')['error']
    assert not list((store / 'classified/t5').glob('*.jsonl'))


@pytest.mark.parametrize('location', ['body', 'query'])
def test_api_rejects_direct_threshold(store, monkeypatch, location):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.routers import training as router
    app = FastAPI()
    app.include_router(router.router)
    monkeypatch.setattr(router.threading, 'Thread', lambda **kw: pytest.fail('must reject before starting job'))
    response = TestClient(app).post(
        '/train' + ('?escalate_threshold=.9' if location == 'query' else ''),
        json={'sid': 't5', **({'escalate_threshold': .9} if location == 'body' else {})})
    assert response.status_code == 422


@pytest.mark.parametrize('use_tf', [False, True])
def test_backend_selection_and_api_status(store, monkeypatch, use_tf):
    import builtins
    import types
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.routers import training as router
    seed()
    stub_models(monkeypatch)
    def forbidden(*args):
        pytest.fail('wrong backend')
    monkeypatch.setattr(training, '_train_sklearn' if use_tf else '_train_tensorflow', forbidden)
    original_import = builtins.__import__
    def import_module(name, *args, **kwargs):
        if name == 'tensorflow':
            if use_tf:
                return types.ModuleType('tensorflow')
            raise ImportError('test without TensorFlow')
        return original_import(name, *args, **kwargs)
    monkeypatch.setattr(builtins, '__import__', import_module)
    class InlineThread:
        def __init__(self, target, daemon):
            self.target = target
        def start(self):
            self.target()
    monkeypatch.setattr(router.threading, 'Thread', InlineThread)
    app = FastAPI()
    app.include_router(router.router)
    client = TestClient(app)
    assert client.post('/train', json={'sid': 't5'}).json() == {'sid': 't5', 'status': 'started'}
    status = client.get('/train-status/t5').json()
    assert status['status'] == 'done', status
    assert {'progress', 'phase', 'total', 'relevant', 'irrelevant', 'scores', 'models'} <= status.keys()
    assert status['phase'] == ('complete' if use_tf else 'complete (sklearn fallback)')


def test_small_sample_boundary_and_invalid_probabilities():
    c = conformal()
    assert c.calibrate([.9] * 32, [1] * 32, alpha=.03)['escalate_threshold'] is None
    assert c.calibrate([.9] * 33, [1] * 33, alpha=.03)['escalate_threshold'] == pytest.approx(.1)
    assert c.calibrate([], [], alpha=.03)['calibration']['quantile'] is None
    for p in ([float('nan')], [1.1], [-.1]):
        with pytest.raises(ValueError, match='Probabilities'):
            c.calibrate(p, [1], alpha=.03)
    with pytest.raises(ValueError, match='labels'):
        c.calibrate([.8], [], alpha=.03)


def test_config_alpha_and_calibration_size(store, monkeypatch):
    seed(20)
    stub_models(monkeypatch)
    training.train_models({'sid': 't5', 'calibration_size': 10}, alpha=.1)
    status = training.job_manager.get('train', 't5')
    assert status['status'] == 'done', status
    assert status['alpha'] == .1
    assert status['calibration']['n'] == 10
    assert status['calibration']['training_n'] == 10


def test_human_overrides_model_without_inventing_reviewer(store, monkeypatch):
    labeled, _ = seed()
    labeled[0].pop('reviewed_by')
    s3.save_json('sessions/t5/session.json', {'labeledData': labeled})
    stub_models(monkeypatch)
    fit = training._train_sklearn
    def wrapped_fit(*args):
        predict, scores, models = fit(*args)
        def wrapped_predict(texts):
            values = predict(texts)
            if len(texts) == 4:  # Classification batch only; keep calibration fixed.
                values[-1] = .99
            return values
        return wrapped_predict, scores, models
    monkeypatch.setattr(training, '_train_sklearn', wrapped_fit)
    monkeypatch.setattr(training, '_train_tensorflow', wrapped_fit)
    training.train_models({'sid': 't5'}, alpha=.03)
    row = next(r for r in s3.load_data('classified/t5/') if r.get('doc_id') == 'd0')
    assert row['decision'] == 'human'
    assert row['label'] == 'irrelevant'
    assert row['relevance_score'] == .99
    assert row['reviewed_by'] is None
    assert training.job_manager.get('train', 't5')['calibration']['missing_reviewer_ids'] == 1


def test_empty_request_is_validation_error():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.routers.training import router
    app = FastAPI()
    app.include_router(router)
    assert TestClient(app).post('/train').status_code == 422


@pytest.mark.parametrize('expected_alpha', [.10, .05, .03])
def test_api_passes_snapshot_alpha_to_service(monkeypatch, expected_alpha):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.routers import training as router

    received = []
    monkeypatch.setattr(router, 'train_models', lambda config, **values: received.append({**config, **values}))
    from app.services.registry import registry
    registry.edit('constants', {'alpha': expected_alpha})
    registry.start_session('t5b')
    monkeypatch.setattr(router.job_manager, 'set', lambda *args: None)

    class InlineThread:
        def __init__(self, target, daemon):
            self.target = target

        def start(self):
            self.target()

    monkeypatch.setattr(router.threading, 'Thread', InlineThread)
    app = FastAPI()
    app.include_router(router.router, prefix='/api')
    response = TestClient(app).post('/api/train', json={'sid': 't5b'})
    assert response.status_code == 200
    assert received == [{'sid': 't5b', 'bk': '', 'problemDef': '', 'alpha': expected_alpha}]


@pytest.mark.parametrize('alpha', [0, 1, -.1, 1.1, 'invalid', '0.10', None, True, False])
def test_api_rejects_invalid_alpha(monkeypatch, alpha):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.routers import training as router

    def forbidden(*args, **kwargs):
        pytest.fail('must reject before starting job')

    monkeypatch.setattr(router.job_manager, 'set', forbidden)
    monkeypatch.setattr(router.threading, 'Thread', forbidden)
    app = FastAPI()
    app.include_router(router.router, prefix='/api')
    response = TestClient(app).post('/api/train', json={'sid': 't5b', 'alpha': alpha})
    assert response.status_code == 422
    assert 'alpha is fixed' in response.json()['detail']
