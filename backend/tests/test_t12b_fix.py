"""Regression coverage for configuration/behavior agreement."""
import numpy as np
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.services import clustering, registry, s3


def test_below_median_cannot_publish_contradictory_bands(golden_classified):
    # Before the fix P20 is recorded, yet documents above it are labeled core.
    # Rejection is the intended repair; accepting it must never lie about bands.
    try:
        result = clustering._build_result(golden_classified()['records'], 's', {},
            k_scan_range={'min': 3, 'max': 3}, edge_percentile=20)
    except ValueError as exc:
        assert 'edge_percentile' in str(exc)
        return
    for cluster in result['clusters']:
        edge_distance = np.percentile([d['dist_centroid'] for d in cluster['documents']], 20)
        for doc in cluster['documents']:
            if doc['dist_centroid'] > edge_distance:
                assert doc['band'] == 'edge', (edge_distance, doc['dist_centroid'], doc['band'])


@pytest.mark.parametrize('persisted', [False, True])
@pytest.mark.parametrize('value', [0, 20, 50, 100.1])
def test_registry_rejects_invalid_edge_even_with_old_metadata(persisted, value):
    if persisted:
        state = registry._defaults()
        state['constants']['items']['edge_percentile']['range'] = {'min': 0, 'max': 100}
        s3.save_json('admin/registry.json', state)
    with pytest.raises(ValueError):
        registry.registry.edit('constants', {'edge_percentile': value})


@pytest.mark.parametrize('location', ['body', 'query'])
def test_opportunities_rejects_override_before_reading_artifacts(monkeypatch, location):
    from app.routers import cam
    app = FastAPI()
    app.include_router(cam.router)
    registry.start_session('s')
    monkeypatch.setattr(cam.cam, 'load_latest', lambda *args: {})
    monkeypatch.setattr(cam.cam, 'aggregate_opportunities', lambda *args, **kwargs: {})
    response = TestClient(app).request('GET', '/api/cam/opportunities/s/p',
        params={'satisfaction_min_n': 1} if location == 'query' else {},
        json={'satisfaction_min_n': 1} if location == 'body' else {})
    assert response.status_code == 422, response.text
    assert 'satisfaction_min_n' in response.json()['detail']


@pytest.mark.parametrize('value', [50.0001, 60, 90, 100])
def test_valid_edge_records_actual_percentile_distance_and_membership(golden_classified, value):
    registry.registry.edit('constants', {'edge_percentile': value})
    result = clustering._build_result(golden_classified()['records'], 's', {},
        k_scan_range={'min': 3, 'max': 3}, edge_percentile=value)
    for cluster in result['clusters']:
        thresholds = cluster['band_thresholds']
        distances = [d['dist_centroid'] for d in cluster['documents']]
        core, edge = np.percentile(distances, [50, value], method='linear')
        assert set(thresholds) == {'core', 'edge'}
        assert thresholds['core'] == pytest.approx({'percentile': 50, 'distance': core})
        assert thresholds['edge'] == pytest.approx({'percentile': value, 'distance': edge})
        for doc in cluster['documents']:
            distance = doc['dist_centroid']
            assert doc['band'] == ('core' if distance <= core else 'fringe' if distance <= edge else 'edge')


@pytest.mark.parametrize('value', [20, 50, 101, True, float('nan'), float('inf')])
def test_invalid_historical_pin_fails_job_without_rewriting_pin_or_result(golden_classified, value):
    from app.jobs.manager import job_manager
    from app.services.session_config import session_config
    state = registry._defaults()
    state['constants']['items']['edge_percentile']['value'] = value
    state['constants']['items']['edge_percentile']['range'] = {'min': 0, 'max': 100}
    s3.save_json('admin/registry.json', state)
    registry.start_session('s')
    pin_path = s3._DATA_DIR / 'sessions/s/registry.json'
    before = pin_path.read_bytes()
    s3.save_jsonl('classified/s/relevant_20260920.jsonl', golden_classified()['records'])
    clustering.run_clustering({'sid': 's'}, **session_config('s').clustering)
    job = job_manager.get('cluster', 's')
    assert job['status'] == 'error' and 'edge_percentile' in job['error']
    assert s3.list_objects('clusters/s/') == []
    assert pin_path.read_bytes() == before


def test_old_registry_definition_refresh_does_not_write_or_change_values():
    state = registry._defaults()
    item = state['constants']['items']['edge_percentile']
    item['range'] = {'min': 0, 'max': 100}
    item['value'] = 20
    s3.save_json('admin/registry.json', state)
    path = s3._DATA_DIR / 'admin/registry.json'
    before = path.read_bytes()
    current = registry.registry.constants()
    assert current['version'] == state['constants']['version']
    assert current['items']['edge_percentile']['value'] == 20
    assert current['items']['edge_percentile']['range'] == {'min': 50, 'max': 100, 'exclusive_min': True}
    assert path.read_bytes() == before


def test_opportunities_without_override_uses_pin(monkeypatch):
    from app.routers import cam
    app = FastAPI()
    app.include_router(cam.router)
    registry.registry.edit('constants', {'satisfaction_min_n': 7})
    registry.start_session('s')
    registry.registry.edit('constants', {'satisfaction_min_n': 20})
    monkeypatch.setattr(cam.cam, 'load_latest', lambda *args: {'artifact': True})
    def aggregate(source, *, satisfaction_min_n):
        assert source == {'artifact': True}
        return {'used': satisfaction_min_n}
    monkeypatch.setattr(cam.cam, 'aggregate_opportunities', aggregate)
    response = TestClient(app).get('/api/cam/opportunities/s/p')
    assert response.status_code == 200 and response.json() == {'used': 7}
