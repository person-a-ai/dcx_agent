"""Registry contract, real local-storage/API integration and prompt parity."""
import ast
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.services import registry, s3
from app.main import app


@pytest.fixture
def client():
    return TestClient(app)


def audits():
    return s3.load_data('admin/audit/')


def test_ten_constants_metadata(client):
    body = client.get('/api/admin/constants').json()
    assert body['version'] == 1
    expected = dict(alpha=.03, k_scan_range={'min': 3, 'max': 14}, edge_percentile=90,
                    combo_rarity_threshold=.60, alpha_known_penalty=.50,
                    beta_rarity_bonus=.30, coverage_min={'required': 4, 'total': 6},
                    lexical_overlap_min=.40, speculation_max=.30, satisfaction_min_n=20)
    assert {k: v['value'] for k, v in body['items'].items()} == expected
    for item in body['items'].values():
        assert item['provisional'] is True
        assert all(item[k] for k in ('step', 'description', 'type', 'range'))


@pytest.mark.parametrize('name,value', [
    ('alpha', 0), ('alpha', 1), ('alpha', True), ('alpha', '0.1'),
    ('edge_percentile', 101), ('combo_rarity_threshold', -.1),
    ('alpha_known_penalty', 2), ('beta_rarity_bonus', -1),
    ('lexical_overlap_min', 1.1), ('speculation_max', -.1),
    ('satisfaction_min_n', 0), ('satisfaction_min_n', 1.5),
    ('k_scan_range', {'min': 14, 'max': 3}), ('k_scan_range', {'min': 1, 'max': 14}),
    ('k_scan_range', {'min': 3, 'max': 14, 'extra': 1}),
    ('coverage_min', {'required': 7, 'total': 6}),
    ('coverage_min', {'required': 4, 'total': 0}), ('missing', .1),
])
def test_rejected_edit_has_no_write_or_audit(client, name, value):
    before = client.get('/api/admin/constants').json()
    response = client.put('/api/admin/constants', json={'updates': {name: value}})
    assert response.status_code == 422
    assert client.get('/api/admin/constants').json() == before
    assert audits() == []
    assert s3.list_objects('admin/') == []


def test_versions_audit_and_restart(client):
    response = client.put('/api/admin/constants', json={'actor': 'tester', 'updates': {'alpha': .05}})
    assert response.status_code == 200
    assert response.json()['version'] == 2
    record, = audits()
    assert record['actor'] == 'tester'
    assert record['timestamp'] and record['resource'] == 'constants'
    assert record['changes'] == {'alpha': {'before': .03, 'after': .05}}
    assert (record['before_version'], record['after_version']) == (1, 2)
    assert registry.Registry().constants()['items']['alpha']['value'] == .05
    assert client.get('/api/admin/prompts').json()['version'] == 1
    client.put('/api/admin/constants', json={'updates': {'speculation_max': .2}})
    assert audits()[-1]['actor'] is None


def test_session_consumer_integration(client):
    # A non-admin pipeline consumer invokes the production consumption API.
    consumer = FastAPI()

    @consumer.get('/analysis/{sid}')
    def analysis(sid: str):
        from app.services.cam import grade_cell

        snap = registry.for_session(sid)
        grade = grade_cell({'text': 'watch running'}, [{'doc_id': 'd_1', 'quote': 'watch'}],
                          lexical_overlap_min=snap['constants']['lexical_overlap_min']['value'])
        return {'alpha': snap['constants']['alpha']['value'],
                'prompt_set': snap['prompt_set'],
                'prompt': snap['prompts']['cam.describe']['template'], 'grade': grade['grade']}

    old = registry.start_session('old')
    prompt = old['prompts']['cam.describe']['template']
    client.put('/api/admin/constants', json={'updates': {'alpha': .07, 'lexical_overlap_min': .8}})
    result = client.put('/api/admin/prompts', json={'updates': {'cam.describe': prompt + '\nBe concise.'}})
    assert result.status_code == 200
    assert result.json()['version'] == 2
    with TestClient(consumer) as api:
        assert api.get('/analysis/old').json() == {
            'alpha': .03, 'prompt_set': 1, 'prompt': prompt, 'grade': 'confirmed'}
        registry.start_session('new')
        assert api.get('/analysis/new').json()['alpha'] == .07
        assert api.get('/analysis/new').json()['prompt_set'] == 2
        assert api.get('/analysis/new').json()['grade'] == 'inferred'
    assert registry.start_session('old') == old  # Cannot rebind an existing session.
    assert registry.Registry().for_session('old') == old
    with pytest.raises(TypeError):
        old['constants']['alpha']['value'] = .9
    with pytest.raises(TypeError):
        old['constants']['k_scan_range']['value']['min'] = 9
    with pytest.raises(TypeError):
        old['prompts']['cam.describe']['template'] = 'changed'
    assert client.get('/api/session/old/registry').json()['prompt_set'] == 1


def test_legacy_session_is_explicit_failure(client):
    s3.save_json('sessions/legacy/session.json', {'bk': 'old'})
    with pytest.raises(registry.MissingSnapshot):
        registry.for_session('legacy')
    with pytest.raises(registry.MissingSnapshot):
        registry.start_session('legacy')
    assert client.get('/api/session/legacy/registry').status_code == 409
    assert s3.load_json('sessions/legacy/registry.json') is None


def test_prompt_validation_and_audit(client):
    before = client.get('/api/admin/prompts').json()
    template = before['items']['cam.describe']['template']
    for bad in [template + '{unknown}', template + '{schema.__class__}',
                template.replace('{schema}', ''), template + '{schema!r}',
                template + '{schema:{unknown}}', '{', '', 5]:
        assert client.put('/api/admin/prompts', json={'updates': {'cam.describe': bad}}).status_code == 422
    assert audits() == []
    assert client.get('/api/admin/prompts').json() == before
    edited = template + '\nUse short sentences.'
    assert client.put('/api/admin/prompts', json={'updates': {'cam.describe': edited}}).status_code == 200
    record, = audits()
    assert record['resource'] == 'prompts'
    assert record['changes']['cam.describe'] == {'before': template, 'after': edited}
    assert record['actor'] is None and record['timestamp']
    assert registry.Registry().prompts()['items']['cam.describe']['template'] == edited


@pytest.mark.parametrize('populated', [False, True])
def test_externalized_prompts_equal_source_strings(populated):
    root = Path(__file__).parents[1]
    entries = registry.Registry().prompts()['items']
    assert len(entries) == 10
    # Evaluate only checked-in source expressions in tests, never stored/admin templates.
    context = dict(bk='워치', problem_def='', target_desc='러너', existing_str='없음',
                   req=SimpleNamespace(bk='워치', category='감각', problemDef=''),
                   pipeline_ctx='', persona_info='', cluster_info='', rag_context='검색',
                   query='질문', persona_json='[]', cluster_samples='', j=0, text='원문',
                   json=json, _Draft=SimpleNamespace(model_json_schema=lambda: {'type': 'object'}),
                   actions={'a': {'action_id': 'a'}}, scopes={'a': []}, exc=ValueError('bad'))
    if populated:
        context.update(problem_def='러닝 {경험}', pipeline_ctx='단계 10', persona_info='페르소나',
                       cluster_info='클러스터', cluster_samples='샘플',
                       req=SimpleNamespace(bk='워치', category='감각', problemDef='운동'))
    from app.services.session_config import Prompts
    context['prompts'] = Prompts(entries)
    seen = set()
    for entry in entries.values():
        tree = ast.parse((root / entry['source']).read_text())
        node = next(n for n in ast.walk(tree) if isinstance(n, (ast.Assign, ast.AugAssign))
                    and n.lineno == entry['line'])
        original = eval(compile(ast.Expression(node.value), '<checked-in-prompt>', 'eval'), context)
        bindings = {key: eval(expr, context) for key, expr in entry['bindings'].items()}
        assert entry['template'].format_map(bindings) == original
        assert entry['runtime_wired'] == (entry['source'] == 'app/services/cam.py')
        seen.add((entry['source'], entry['line']))
    # Discover all prompt assignments independently so omissions fail too.
    discovered = set()
    for file in ['services/claude.py', 'utils/text.py', 'services/cam.py', 'routers/keywords.py', 'routers/chat.py']:
        source = 'app/' + file
        for node in ast.walk(ast.parse((root / source).read_text())):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target] if isinstance(node, ast.AugAssign) else []
            if any(isinstance(t, ast.Name) and t.id == 'prompt' for t in targets):
                discovered.add((source, node.lineno))
    assert seen == discovered


def test_inline_fstrings_read_only(client):
    items = client.get('/api/admin/prompts').json()['items']
    readonly = {k: v for k, v in items.items() if v['read_only']}
    assert len(readonly) == 8
    for name, item in readonly.items():
        assert client.put('/api/admin/prompts', json={
            'updates': {name: item['template'] + 'changed'}}).status_code == 422
    assert audits() == []


def test_batch_validation_is_atomic(client):
    response = client.put('/api/admin/constants', json={'updates': {'alpha': .1, 'speculation_max': 2}})
    assert response.status_code == 422
    assert registry.registry.constants()['items']['alpha']['value'] == .03
    assert audits() == []


@pytest.mark.parametrize('value', [float('nan'), float('inf'), -float('inf')])
def test_nonfinite_rejected(value):
    with pytest.raises(ValueError):
        registry.registry.edit('constants', {'alpha': value})
    assert audits() == []


def test_storage_failure_does_not_activate_edit(monkeypatch):
    def fail(*args, **kwargs):
        raise OSError('storage unavailable')

    with monkeypatch.context() as m:
        m.setattr(s3, 'save_jsonl', fail)
        with pytest.raises(OSError):
            registry.registry.edit('constants', {'alpha': .1})
    assert registry.registry.constants()['version'] == 1
    assert audits() == []
    with monkeypatch.context() as m:
        m.setattr(s3, 'save_json_cas', fail)
        with pytest.raises(OSError):
            registry.registry.edit('constants', {'alpha': .1})
    assert registry.registry.constants()['version'] == 1
    intent, = audits()
    assert intent['status'] == 'intent'
    assert intent['audit_id'] not in registry.registry._state().get('applied_audits', [])


def test_session_save_cannot_replace_sidecar(client):
    snapshot = registry.start_session('saved')
    assert client.post('/save-session', json={'sid': 'saved', 'data': {'bk': 'watch'}}).status_code == 200
    assert registry.for_session('saved') == snapshot


def test_save_session_pins_config_through_real_api(client, monkeypatch):
    response = client.post('/save-session', json={'sid': 'api-old', 'data': {'step': 1}})
    assert response.json() == {'status': 'saved', 'warnings': []}
    snapshot = s3.load_json_strict('sessions/api-old/registry.json')
    assert snapshot is not None
    original_bytes = (s3._DATA_DIR / 'sessions/api-old/registry.json').read_bytes()
    prompt = snapshot['prompts']['cam.describe']['template']
    assert client.put('/api/admin/constants', json={'updates': {'alpha': .07}}).status_code == 200
    assert client.put('/api/admin/prompts', json={
        'updates': {'cam.describe': prompt + '\nBe concise.'}}).status_code == 200

    # Even an identical rewrite is forbidden on a subsequent save.
    original_cas = s3.save_json_cas

    def no_rewrite(key, *args, **kwargs):
        assert key != 'sessions/api-old/registry.json'
        return original_cas(key, *args, **kwargs)

    monkeypatch.setattr(s3, 'save_json_cas', no_rewrite)
    assert client.post('/save-session', json={
        'sid': 'api-old', 'data': {'step': 2}}).json() == {'status': 'saved', 'warnings': []}
    assert s3.load_json_strict('sessions/api-old/session.json') == {'step': 2}
    assert (s3._DATA_DIR / 'sessions/api-old/registry.json').read_bytes() == original_bytes
    old = client.get('/api/session/api-old/registry').json()
    assert old == snapshot
    assert (old['constants_version'], old['prompt_set']) == (1, 1)
    assert old['constants']['alpha']['value'] == .03
    assert old['prompts']['cam.describe']['template'] == prompt

    assert client.post('/save-session', json={
        'sid': 'api-new', 'data': {'step': 1}}).json() == {'status': 'saved', 'warnings': []}
    new = client.get('/api/session/api-new/registry').json()
    assert (new['constants_version'], new['prompt_set']) == (2, 2)
    assert new['constants']['alpha']['value'] == .07
    assert new['prompts']['cam.describe']['template'] == prompt + '\nBe concise.'


def test_save_legacy_session_preserves_data_without_rebinding(client):
    s3.save_json('sessions/legacy/session.json', {'step': 1})
    response = client.post('/save-session', json={'sid': 'legacy', 'data': {'step': 2}})
    assert response.json() == {'status': 'saved', 'warnings': [{'code': 'registry_snapshot_missing'}]}
    assert s3.load_json_strict('sessions/legacy/session.json') == {'step': 2}
    assert s3.load_json_strict('sessions/legacy/registry.json') is None
    assert client.get('/api/session/legacy/registry').status_code == 409


def test_existing_snapshot_survives_live_registry_capture_failure(client, monkeypatch):
    assert client.post('/save-session', json={'sid': 'already-pinned', 'data': {}}).json()['status'] == 'saved'
    original_bytes = (s3._DATA_DIR / 'sessions/already-pinned/registry.json').read_bytes()
    original_read = s3.load_json_versioned

    def unavailable(key):
        if key == 'admin/registry.json':
            pytest.fail('existing saves must not read live registry')
        return original_read(key)

    monkeypatch.setattr(s3, 'load_json_versioned', unavailable)
    assert client.post('/save-session', json={
        'sid': 'already-pinned', 'data': {'step': 2}}).json() == {
            'status': 'saved', 'warnings': []}
    assert s3.load_json_strict('sessions/already-pinned/session.json') == {'step': 2}
    assert (s3._DATA_DIR / 'sessions/already-pinned/registry.json').read_bytes() == original_bytes


@pytest.mark.parametrize('failure', ['read', 'list', 'state', 'write', 'snapshot_write'])
def test_new_session_snapshot_failure_leaves_no_body(client, monkeypatch, failure):
    reached = []
    target = {'read': 'sessions/failed-pin/registry.json',
              'list': 'sessions/failed-pin/', 'state': 'admin/registry.json',
              'write': 'sessions/failed-pin/session.json',
              'snapshot_write': 'sessions/failed-pin/registry.json'}[failure]
    method = {'read': 'load_json_strict', 'list': 'list_objects_strict',
              'state': 'load_json_versioned', 'write': 'save_json_cas',
              'snapshot_write': 'save_json_cas'}[failure]
    original = getattr(s3, method)

    def unavailable(*args, **kwargs):
        if args[0] == target:
            reached.append(args[0])
            raise OSError('snapshot storage unavailable')
        return original(*args, **kwargs)

    with monkeypatch.context() as m:
        m.setattr(s3, method, unavailable)
        body = client.post('/save-session', json={
            'sid': 'failed-pin', 'data': {'step': 1, 'known_insights': []}}).json()
    assert reached == [target]
    assert s3.load_json_strict('sessions/failed-pin/session.json') is None
    assert body['status'] == 'error'
    assert body['warnings'] == [
        {'code': 'known_insights_out_of_range', 'count': 0, 'expected': [5, 10]}]
    assert (s3.load_json_strict('sessions/failed-pin/registry.json') is not None) == (failure == 'write')
    assert client.put('/api/admin/constants', json={'updates': {'alpha': .07}}).status_code == 200
    assert client.post('/save-session', json={
        'sid': 'failed-pin', 'data': {'step': 2}}).json() == {
            'status': 'saved', 'warnings': []}
    assert client.get('/api/session/failed-pin/registry').json()['constants']['alpha']['value'] == (
        .03 if failure == 'write' else .07)


def test_save_session_ambiguous_snapshot_write_keeps_original(client, monkeypatch):
    original = s3.save_json_cas

    def ambiguous(*args, **kwargs):
        original(*args, **kwargs)
        if args[0].endswith('/registry.json'):
            raise OSError('response lost')

    with monkeypatch.context() as m:
        m.setattr(s3, 'save_json_cas', ambiguous)
        result = client.post('/save-session', json={'sid': 'ambiguous', 'data': {'step': 1}}).json()
        assert result['status'] == 'error'
        assert s3.load_json_strict('sessions/ambiguous/session.json') is None
    snapshot = s3.load_json_strict('sessions/ambiguous/registry.json')
    assert snapshot is not None
    client.put('/api/admin/constants', json={'updates': {'alpha': .07}})
    assert client.post('/save-session', json={
        'sid': 'ambiguous', 'data': {'step': 2}}).json() == {'status': 'saved', 'warnings': []}
    assert client.get('/api/session/ambiguous/registry').json() == snapshot


@pytest.mark.parametrize('persisted', [False, True])
def test_constants_get_explains_provisional_even_for_existing_state(client, persisted):
    if persisted:
        state = registry._defaults()
        for item in state['constants']['items'].values():
            item.pop('provisional_meaning', None)
        s3.save_json('admin/registry.json', state)
    body = client.get('/api/admin/constants').json()
    for item in body['items'].values():
        assert item['provisional'] is True
        assert item['provisional_meaning'] == '잠정은 기본값이 아니라 실측으로 정해질 값이라는 뜻입니다.'


@pytest.mark.parametrize('sid', ['../escape', '', 'a/b', '..', 'a.b'])
def test_invalid_session_key_rejected(sid):
    with pytest.raises(ValueError):
        registry.start_session(sid)
    with pytest.raises(ValueError):
        registry.for_session(sid)


def _edit_worker(barrier, results, name, value):
    # fork inherits the real test directory, but has its own registry RLock.
    original = s3.save_jsonl

    def synchronized_audit(*args, **kwargs):
        original(*args, **kwargs)
        barrier.wait(timeout=10)

    s3.save_jsonl = synchronized_audit
    try:
        registry.Registry().edit('constants', {name: value})
        results.put(('ok', name))
    except Exception as exc:
        results.put((type(exc).__name__, name))


@pytest.mark.parametrize('initialized', [False, True])
def test_major1_real_two_process_edits(initialized):
    import multiprocessing

    if initialized:
        s3.save_json('admin/registry.json', registry._defaults())
    ctx = multiprocessing.get_context('fork')
    barrier, results = ctx.Barrier(2), ctx.Queue()
    workers = [ctx.Process(target=_edit_worker, args=(barrier, results, name, value))
               for name, value in [('alpha', .1), ('speculation_max', .2)]]
    for worker in workers:
        worker.start()
    try:
        for worker in workers:
            worker.join(15)
            assert worker.exitcode == 0
        outcomes = [results.get(timeout=2) for _ in workers]
        state = registry.Registry().constants()
        for status, name in outcomes:
            if status == 'ok':
                assert state['items'][name]['value'] == {'alpha': .1, 'speculation_max': .2}[name], outcomes
        assert sorted(status for status, _ in outcomes) == ['StorageConflict', 'ok']
        intents = audits()
        assert len(intents) == 2
        applied = registry.Registry()._state()['applied_audits']
        assert len(applied) == 1
        assert sum(event['audit_id'] in applied for event in intents) == 1
    finally:
        for worker in workers:
            if worker.is_alive():
                worker.terminate()
                worker.join()
        results.close()


def test_major2_write_succeeded_response_failed(monkeypatch):
    method = 'save_json_cas' if hasattr(s3, 'save_json_cas') else 'save_json'
    original = getattr(s3, method)

    def ambiguous_write(*args, **kwargs):
        original(*args, **kwargs)
        raise OSError('response lost after successful write')

    monkeypatch.setattr(s3, method, ambiguous_write)
    with pytest.raises(OSError):
        registry.Registry().edit('constants', {'alpha': .1})
    assert registry.Registry().constants()['items']['alpha']['value'] == .1
    intent, = audits()
    assert intent['audit_id'] in registry.Registry()._state()['applied_audits']
    # Later edits retain evidence for the ambiguous earlier write.
    monkeypatch.setattr(s3, method, original)
    registry.Registry().edit('constants', {'speculation_max': .2})
    assert intent['audit_id'] in registry.Registry()._state()['applied_audits']


def test_major3_real_listing_failure_does_not_initialize(monkeypatch):
    s3.save_json('sessions/legacy/session.json', {'bk': 'old'})
    original = Path.iterdir

    def broken_listing(path):
        if path == s3._DATA_DIR / 'sessions/legacy':
            raise OSError('listing unavailable')
        return original(path)

    # rglob silently suppresses some OS failures; emulate the existing S3 wrapper's
    # [] fallback while the strict variant must expose the underlying failure.
    def failed_s3_list(**kwargs):
        raise OSError('listing unavailable')

    monkeypatch.setattr(s3, 's3', SimpleNamespace(list_objects_v2=failed_s3_list))
    monkeypatch.setattr(s3, 'list_objects', s3._s3_list_objects)
    monkeypatch.setattr(Path, 'iterdir', broken_listing)
    with pytest.raises(OSError, match='listing unavailable'):
        registry.start_session('legacy')
    assert s3.load_json('sessions/legacy/registry.json') is None


def test_state_read_and_list_failure_never_defaults(monkeypatch):
    s3.save_json('admin/registry.json', registry._defaults())
    original = Path.read_bytes

    def fail_read(path):
        if path.name == 'registry.json':
            raise OSError('read unavailable')
        return original(path)

    monkeypatch.setattr(Path, 'read_bytes', fail_read)
    monkeypatch.setattr(s3, 'load_json', lambda key: None)
    monkeypatch.setattr(s3, 'list_objects', lambda prefix: [])
    with pytest.raises(OSError, match='read unavailable'):
        registry.Registry().constants()


def test_snapshot_create_conflict_returns_winner(monkeypatch):
    original = s3.save_json_cas
    winner = {'sid': 'race', 'constants_version': 99}

    def race(key, data, version):
        if key.endswith('/registry.json'):
            original(key, winner, None)
        return original(key, data, version)

    monkeypatch.setattr(s3, 'save_json_cas', race)
    assert registry.start_session('race') == winner
    assert s3.load_json_strict('sessions/race/registry.json') == winner


def test_snapshot_read_failure_never_rebinds(monkeypatch):
    registry.start_session('existing')
    def unavailable(key):
        raise OSError('snapshot unavailable')
    monkeypatch.setattr(s3, 'load_json_strict', unavailable)
    with pytest.raises(OSError):
        registry.start_session('existing')


@pytest.mark.parametrize('pause_at', ['list', 'before_create', 'after_create', 'state_read', 'snapshot_read'])
@pytest.mark.parametrize('delete_body', [False, True])
def test_delayed_worker_cannot_encounter_body_only_save(client, monkeypatch, pause_at, delete_body):
    """Independent workers: failed B never leaves an unpinned body, even across DELETE."""
    from concurrent.futures import ThreadPoolExecutor
    from copy import deepcopy
    from threading import Event, RLock, local
    from app.routers import sessions

    objects = {}
    storage_lock = RLock()
    worker = local()
    checked, resume = Event(), Event()

    class WorkerLocks:
        def __enter__(self):
            if not hasattr(worker, 'lock'):
                worker.lock = RLock()
            worker.lock.acquire()

        def __exit__(self, *args):
            worker.lock.release()

    def read(key):
        with storage_lock:
            return deepcopy(objects.get(key))

    def strict_read(key):
        if getattr(worker, 'name', None) == 'B' and key.endswith('/registry.json'):
            raise OSError('B snapshot read unavailable')
        if (getattr(worker, 'name', None) == 'A' and pause_at == 'snapshot_read'
                and key.endswith('/registry.json')):
            pause()
        return read(key)

    def versioned(key):
        if (getattr(worker, 'name', None) == 'A' and pause_at == 'state_read'
                and key == 'admin/registry.json'):
            pause()
        value = read(key)
        return value, None if value is None else json.dumps(value, sort_keys=True)

    def save(key, value):
        with storage_lock:
            objects[key] = deepcopy(value)

    def delete(key):
        with storage_lock:
            objects.pop(key, None)

    def pause():
        checked.set()
        assert resume.wait(10)

    def cas(key, value, expected):
        first_pin = (getattr(worker, 'name', None) == 'A'
                      and key == 'sessions/interleaved/registry.json')
        if first_pin and pause_at == 'before_create':
            pause()
        with storage_lock:
            stored = read(key)
            actual = None if stored is None else json.dumps(stored, sort_keys=True)
            if actual != expected:
                raise s3.StorageConflict('already written')
            save(key, value)
        if first_pin and pause_at == 'after_create':
            pause()

    def listing(prefix):
        with storage_lock:
            result = [key for key in objects if key.startswith(prefix)]
        if getattr(worker, 'name', None) == 'A' and pause_at == 'list':
            assert result == []
            pause()
        return result

    monkeypatch.setattr(registry, '_LOCK', WorkerLocks())
    monkeypatch.setattr(s3, 'load_json', read)
    monkeypatch.setattr(s3, 'load_json_strict', strict_read)
    monkeypatch.setattr(s3, 'load_json_versioned', versioned)
    monkeypatch.setattr(s3, 'save_json_cas', cas)
    monkeypatch.setattr(s3, 'save_jsonl', save)
    monkeypatch.setattr(s3, 'list_objects_strict', listing)
    monkeypatch.setattr(s3, 'delete_object', delete)
    original_normalize = sessions._normalize_known_insights

    def normalize(data):
        # Tag the actual route thread; each worker has an independent RLock.
        worker.name = data['step']
        return original_normalize(data)

    monkeypatch.setattr(sessions, '_normalize_known_insights', normalize)

    def reject_b():
        result = client.post('/save-session', json={
            'sid': 'interleaved', 'data': {'step': 'B'}}).json()
        assert result['status'] == 'error'
        assert read('sessions/interleaved/session.json') is None

    def edit():
        assert client.put('/api/admin/constants', json={
            'updates': {'alpha': .07}}).status_code == 200

    # Review counterexample 2: B fails and settings change BEFORE A enters.
    if pause_at == 'snapshot_read':
        reject_b()
        edit()
    with ThreadPoolExecutor(max_workers=1) as pool:
        delayed = pool.submit(client.post, '/save-session', json={
            'sid': 'interleaved', 'data': {'step': 'A'}})
        try:
            assert checked.wait(10)
            if pause_at != 'snapshot_read':
                reject_b()
                edit()
            if delete_body:
                assert client.delete('/delete-session/interleaved').json() == {'status': 'ok'}
                assert read('sessions/interleaved/session.json') is None
        finally:
            resume.set()
        result = delayed.result(timeout=10).json()
    assert result == {'status': 'saved', 'warnings': []}
    snapshot = client.get('/api/session/interleaved/registry')
    # Even DELETE immediately after publication must leave A's body pinned.
    assert snapshot.status_code == 200
    expected = .03 if pause_at in ('before_create', 'after_create') else .07
    assert snapshot.json()['constants']['alpha']['value'] == expected
    assert read('sessions/interleaved/session.json') == {'step': 'A'}
    # DELETE retains the reservation; same-SID recreation inherits old settings.
    assert client.delete('/delete-session/interleaved').json() == {'status': 'ok'}
    assert client.put('/api/admin/constants', json={'updates': {'alpha': .09}}).status_code == 200
    assert client.post('/save-session', json={
        'sid': 'interleaved', 'data': {'step': 'resumed'}}).json()['status'] == 'saved'
    assert client.get('/api/session/interleaved/registry').json() == snapshot.json()


@pytest.mark.parametrize('persisted', [False, True])
def test_failed_body_save_retains_pin_for_retry(client, monkeypatch, persisted):
    original = s3.save_json_cas

    def fail(key, data, expected):
        if not key.endswith('/session.json'):
            return original(key, data, expected)
        assert s3.load_json_strict(key.replace('session.json', 'registry.json')) is not None
        if persisted:
            original(key, data, expected)
        raise OSError('body write failed or response lost')

    with monkeypatch.context() as m:
        m.setattr(s3, 'save_json_cas', fail)
        result = client.post('/save-session', json={
            'sid': 'ambiguous-body', 'data': {'step': 1}}).json()
    assert result['status'] == 'error'
    snapshot = client.get('/api/session/ambiguous-body/registry').json()
    assert snapshot['constants']['alpha']['value'] == .03
    client.put('/api/admin/constants', json={'updates': {'alpha': .07}})
    result = client.post('/save-session', json={
        'sid': 'ambiguous-body', 'data': {'step': 2}}).json()
    assert result == {'status': 'saved', 'warnings': []}
    assert client.get('/api/session/ambiguous-body/registry').json() == snapshot


@pytest.mark.parametrize('legacy', [False, True])
@pytest.mark.parametrize('sidecar_failure', [False, True])
def test_existing_save_bypasses_registry_initialization(client, monkeypatch, legacy, sidecar_failure):
    from app.services import session_body

    sid = 'ongoing'
    if not legacy:
        registry.start_session(sid)
    s3.save_json(f'sessions/{sid}/session.json', {'step': 1})
    original = s3.load_json_strict

    def forbidden(*args, **kwargs):
        pytest.fail('ongoing save must not initialize or read live settings')

    def read(key):
        if sidecar_failure and key.endswith('/registry.json'):
            raise OSError('sidecar unavailable')
        return original(key)

    monkeypatch.setattr(session_body, 'start_session', forbidden)
    monkeypatch.setattr(registry.Registry, '_state', forbidden)
    monkeypatch.setattr(s3, 'load_json_strict', read)
    result = client.post('/save-session', json={'sid': sid, 'data': {'step': 2}}).json()
    code = 'registry_snapshot_unavailable' if sidecar_failure else 'registry_snapshot_missing' if legacy else None
    assert result == {'status': 'saved', 'warnings': [{'code': code}] if code else []}
    assert original(f'sessions/{sid}/session.json') == {'step': 2}
    if legacy:
        assert original(f'sessions/{sid}/registry.json') is None


def test_change012_legacy_delete_recreate_interleaving(client, monkeypatch):
    """Real routes and disk CAS; wrappers only pause request execution."""
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    key = 'sessions/legacy/session.json'
    s3.save_json(key, {'step': 'old'})
    c_checked, c_resume, a_checked, a_resume = (Event() for _ in range(4))
    original_read = s3.load_json_strict
    original_list = s3.list_objects_strict

    def read(key):
        result = original_read(key)
        if key == 'sessions/legacy/registry.json' and not c_checked.is_set():
            assert result is None
            c_checked.set()
            assert c_resume.wait(10)
        return result

    def listing(prefix):
        result = original_list(prefix)
        if prefix == 'sessions/legacy/' and not result:
            a_checked.set()
            assert a_resume.wait(10)
        return result

    monkeypatch.setattr(s3, 'load_json_strict', read)
    monkeypatch.setattr(s3, 'list_objects_strict', listing)
    with ThreadPoolExecutor(max_workers=2) as pool:
        c = pool.submit(client.post, '/save-session', json={'sid': 'legacy', 'data': {'step': 'C'}})
        try:
            assert c_checked.wait(10)  # 1: legacy branch, before write
            assert client.delete('/delete-session/legacy').json() == {'status': 'ok'}
            assert client.put('/api/admin/constants', json={'updates': {'alpha': .07}}).status_code == 200
            a = pool.submit(client.post, '/save-session', json={'sid': 'legacy', 'data': {'step': 'A'}})
            assert a_checked.wait(10)  # 3: absent body, snapshot and listing
            c_resume.set()
            c_result = c.result(timeout=10).json()  # 4: stale writer
            body_after_c = s3.load_json_strict(key)
            snapshot_after_c = s3.load_json_strict('sessions/legacy/registry.json')
            a_resume.set()
            a_result = a.result(timeout=10).json()  # 5: new lifecycle
        finally:
            c_resume.set()
            a_resume.set()
    assert c_result['status'] == 'error', c_result
    assert c_result['code'] == 'storage_conflict'
    assert body_after_c is None and snapshot_after_c is None
    assert a_result == {'status': 'saved', 'warnings': []}
    assert client.get('/session/legacy').json()['data'] == {'step': 'A'}
    assert client.get('/api/session/legacy/registry').json()['constants']['alpha']['value'] == .07


@pytest.mark.parametrize('failure', [None, 'body', 'snapshot'])
def test_change012_delete_retains_snapshot_and_handles_body_failure(client, monkeypatch, failure):
    assert client.post('/save-session', json={'sid': 'delete', 'data': {'step': 1}}).json()['status'] == 'saved'
    snapshot = s3.load_json_strict('sessions/delete/registry.json')
    original = s3.delete_object
    calls = []

    def delete(key):
        calls.append(key)
        if failure and key.endswith('/session.json' if failure == 'body' else '/registry.json'):
            raise OSError('delete unavailable')
        return original(key)

    monkeypatch.setattr(s3, 'delete_object', delete)
    result = client.delete('/delete-session/delete').json()
    assert result['status'] == ('error' if failure == 'body' else 'ok')
    expected = ['sessions/delete/session.json']
    assert calls == expected
    assert (s3.load_json_strict(expected[0]) is not None) == (failure == 'body')
    # A snapshot deletion failure is unreachable: DELETE must never touch it.
    assert s3.load_json_strict('sessions/delete/registry.json') == snapshot
    if failure != 'body':
        assert client.get('/sessions').json() == {'status': 'ok', 'sessions': []}
        assert client.delete('/delete-session/delete').json() == {'status': 'ok'}
        assert s3.load_json_strict(expected[0]) is None
        assert s3.load_json_strict('sessions/delete/registry.json') == snapshot


def test_change012_list_omits_reservations_and_empty_prefixes(client):
    registry.start_session('reserved')
    s3.save_json('sessions/artifacts/result.json', {'result': 1})
    s3.save_json('sessions/empty/session.json', {})
    assert client.get('/sessions').json() == {
        'status': 'ok', 'sessions': [{'sid': 'empty', 'bk': '', 'step': ''}]}


def test_change012_delete_immediately_after_snapshot_publish(client, monkeypatch):
    """Real routes and disk CAS; pause only after the snapshot is persisted."""
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    published, resume = Event(), Event()
    original = s3.save_json_cas
    snapshot_key = 'sessions/publish-delete/registry.json'
    body_key = 'sessions/publish-delete/session.json'

    def cas(key, data, expected):
        result = original(key, data, expected)
        if key == snapshot_key:
            published.set()
            assert resume.wait(10)
        return result

    monkeypatch.setattr(s3, 'save_json_cas', cas)
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(client.post, '/save-session', json={
            'sid': 'publish-delete', 'data': {'step': 'A'}})
        try:
            assert published.wait(10)
            snapshot = s3.load_json_strict(snapshot_key)
            assert snapshot is not None
            assert s3.load_json_strict(body_key) is None
            assert client.delete('/delete-session/publish-delete').json() == {'status': 'ok'}
        finally:
            resume.set()
        result = pending.result(timeout=10).json()
    assert result == {'status': 'saved', 'warnings': []}
    assert s3.load_json_strict(body_key) == {'step': 'A'}
    assert s3.load_json_strict(snapshot_key) == snapshot
    assert client.get('/api/session/publish-delete/registry').json() == snapshot


def test_change012_deleted_pinned_sid_inherits_original_settings(client):
    """Retaining the reservation is intentional: old settings are safer than an unpinned body."""
    assert client.post('/save-session', json={
        'sid': 'reuse', 'data': {'step': 'old'}}).json() == {'status': 'saved', 'warnings': []}
    snapshot = s3.load_json_strict('sessions/reuse/registry.json')
    assert snapshot['constants']['alpha']['value'] == .03
    assert client.delete('/delete-session/reuse').json() == {'status': 'ok'}
    assert s3.load_json_strict('sessions/reuse/session.json') is None
    assert client.get('/sessions').json() == {'status': 'ok', 'sessions': []}
    assert client.put('/api/admin/constants', json={'updates': {'alpha': .09}}).status_code == 200
    assert client.post('/save-session', json={
        'sid': 'reuse', 'data': {'step': 'new'}}).json() == {'status': 'saved', 'warnings': []}
    assert s3.load_json_strict('sessions/reuse/session.json') == {'step': 'new'}
    assert s3.load_json_strict('sessions/reuse/registry.json') == snapshot
    assert client.get('/api/session/reuse/registry').json() == snapshot
