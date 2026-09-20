"""Real routes and local disk CAS; hooks only schedule pre-write interleavings."""
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest
from fastapi.testclient import TestClient
from app.main import app
from app.services import s3


@pytest.mark.parametrize('cross_save', [False, True])
def test_confirm_cannot_resurrect_deleted_legacy_session(monkeypatch, cross_save):
    client = TestClient(app, raise_server_exceptions=False)
    key = 'sessions/race/session.json'
    artifact = 'insights/race/draft.json'
    s3.save_json(key, {'step': 'old'})
    s3.save_json(artifact, {'sid': 'race', 'timestamp': 'draft', 'insight_id': 'i1',
                            'headline': 'confirmed insight', 'status': 'draft'})
    waiting, resume, absent, resume_save = (Event() for _ in range(4))
    reached = []
    pause_new = Event()
    def pause_write(original):
        def write(path, data, *args):
            if path == key and data.get('known_insights'):
                reached.append('confirm-before-write')
                waiting.set()
                assert resume.wait(10)
            return original(path, data, *args)
        return write
    # Old unconditional writer and new CAS writer both stop at this same boundary.
    monkeypatch.setattr(s3, 'save_json', pause_write(s3.save_json))
    monkeypatch.setattr(s3, 'save_json_cas', pause_write(s3.save_json_cas))
    read = s3.load_json_versioned
    def pause_absent(path):
        result = read(path)
        if pause_new.is_set() and path == key and result[0] is None and not resume.is_set():
            reached.append('new-save-absent')
            absent.set()
            assert resume_save.wait(10)
        return result
    monkeypatch.setattr(s3, 'load_json_versioned', pause_absent)
    with ThreadPoolExecutor(max_workers=2) as pool:
        confirmation = pool.submit(client.post, '/api/insight/race/i1/confirm')
        try:
            assert waiting.wait(5)
            assert client.delete('/delete-session/race').json()['status'] == 'ok'
            assert s3.load_json_strict(key) is None
            if cross_save:
                assert client.put('/api/admin/constants', json={'updates': {'alpha': .09}}).status_code == 200
                pause_new.set()
                saving = pool.submit(client.post, '/save-session', json={'sid': 'race', 'data': {'step': 'new'}})
                assert absent.wait(5)
            resume.set()
            result = confirmation.result(5)
            body_before_new_save = s3.load_json_strict(key)
            if cross_save:
                resume_save.set()
                saved = saving.result(5).json()
            assert result.status_code == 404, result.text
            assert body_before_new_save is None
            assert s3.load_json_strict(artifact)['status'] == 'draft'
            if cross_save:
                assert saved['status'] == 'saved'
                assert s3.load_json_strict(key) == {'step': 'new'}
                assert s3.load_json_strict('sessions/race/registry.json')['constants']['alpha']['value'] == .09
            else:
                assert s3.load_json_strict('sessions/race/registry.json') is None
            assert reached == ['confirm-before-write'] + (['new-save-absent'] if cross_save else [])
        finally:
            resume.set()
            resume_save.set()


def test_corrupt_session_read_fails_without_confirming():
    client = TestClient(app, raise_server_exceptions=False)
    artifact = 'insights/broken/draft.json'
    s3.save_json(artifact, {'sid': 'broken', 'timestamp': 'draft', 'insight_id': 'i1',
                            'headline': 'keep draft', 'status': 'draft'})
    path = s3._local_path('sessions/broken/session.json')
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('{corrupt')
    response = client.post('/api/insight/broken/i1/confirm')
    assert response.status_code == 422  # Existing router maps JSON ValueError to 422.
    assert 'Expecting property name' in response.json()['detail']
    assert path.read_text() == '{corrupt'
    assert s3.load_json_strict(artifact)['status'] == 'draft'


def test_common_protocol_forbids_implicit_creation():
    from app.services import session_body
    observation = session_body.read('absent')
    with pytest.raises(FileNotFoundError):
        session_body.commit(observation, {'step': 'old'})
    assert s3.load_json_strict(observation.key) is None
    assert s3.load_json_strict('sessions/absent/registry.json') is None
