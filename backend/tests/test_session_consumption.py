"""T12b: real snapshot consumption, no implicit defaults or legacy backfill."""
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from app.services import evidence, cam, conformal, insight, registry


def test_old_and_new_sessions_compute_from_their_own_pin():
    from app.services.session_config import session_config
    registry.start_session('old')
    old = session_config('old')
    before = evidence.quality_score(1, 1, 1, True, **old.quality)
    registry.registry.edit('constants', {'alpha_known_penalty': .9, 'beta_rarity_bonus': .1})
    assert evidence.quality_score(1, 1, 1, True, **session_config('old').quality) == before
    registry.start_session('new')
    assert evidence.quality_score(1, 1, 1, True, **session_config('new').quality) == pytest.approx(.11)
    assert before == pytest.approx(.65)


@pytest.mark.parametrize('function,args', [(evidence.quality_score, (1, 1, 1, True)),
    (cam.grade_cell, ({'text': 'a'}, [])), (insight.grade_sentence, ('a', [])),
    (conformal.calibrate, ([.9], [1])), (conformal.calibration_requirements, (20,))])
def test_missing_constants_raise_typeerror(function, args):
    with pytest.raises(TypeError):
        function(*args)


@pytest.mark.parametrize('path,body', [('/train', {'sid': 'old', 'alpha': .1}),
    ('/api/concept/generate', {'sid': 'old', 'lexical_overlap_min': .1})])
def test_client_override_rejected(path, body):
    from app.routers import training, insight as routes
    app = FastAPI()
    app.include_router(training.router)
    app.include_router(routes.router)
    assert TestClient(app).post(path, json=body).status_code == 422


def test_legacy_missing_snapshot_is_explicit_and_not_backfilled():
    from app.services.session_config import session_config
    from app.services import s3
    from fastapi import HTTPException
    with pytest.raises(HTTPException) as exc:
        session_config('legacy')
    assert exc.value.status_code == 409
    assert s3.load_json('sessions/legacy/registry.json') is None


def test_prompt_pin_and_activation_lint():
    from app.services.session_config import session_config
    registry.start_session('old')
    original = session_config('old').prompts.render('cam.retry', input_1='bad')
    with pytest.raises(ValueError):
        registry.registry.edit('prompts', {'cam.retry': '{missing}'})
    registry.registry.edit('prompts', {'cam.retry': 'Retry: {input_1}'})
    registry.start_session('new')
    assert session_config('old').prompts.render('cam.retry', input_1='bad') == original
    assert session_config('new').prompts.render('cam.retry', input_1='bad') == 'Retry: bad'


@pytest.mark.parametrize('path,body,name', [
    ('/cluster', {'sid': 'old'}, 'k_scan_range'),
    ('/cluster', {'sid': 'old'}, 'edge_percentile'),
    ('/api/evidence/collect', {'sid': 'old', 'persona_id': 'p'}, 'alpha_known_penalty'),
    ('/api/evidence/collect', {'sid': 'old', 'persona_id': 'p'}, 'beta_rarity_bonus'),
    ('/api/evidence/collect', {'sid': 'old', 'persona_id': 'p'}, 'coverage_min'),
    ('/api/evidence/search', {'sid': 'old', 'query': 'q', 'filters': {'cluster_id': 'c', 'persona_id': 'p', 'context_id': 'x'}}, 'alpha_known_penalty'),
    ('/api/evidence/search', {'sid': 'old', 'query': 'q', 'filters': {'cluster_id': 'c', 'persona_id': 'p', 'context_id': 'x'}}, 'beta_rarity_bonus'),
    ('/api/evidence/search', {'sid': 'old', 'query': 'q', 'filters': {'cluster_id': 'c', 'persona_id': 'p', 'context_id': 'x'}}, 'coverage_min'),
    ('/api/cam/describe', {'sid': 'old', 'persona_id': 'p'}, 'lexical_overlap_min'),
    ('/api/cam/describe', {'sid': 'old', 'persona_id': 'p'}, 'speculation_max'),
    ('/api/cam/describe', {'sid': 'old', 'persona_id': 'p'}, 'satisfaction_min_n'),
    ('/api/concept/generate', {'sid': 'old'}, 'lexical_overlap_min'),
    ('/train', {'sid': 'old'}, 'alpha'),
])
@pytest.mark.parametrize('location', ['body', 'query'])
def test_each_consuming_endpoint_rejects_overrides(path, body, name, location):
    from app.routers import training, clustering, evidence as er, cam as cr, insight as ir
    app = FastAPI()
    for module in (training, clustering, er, cr, ir):
        app.include_router(module.router)
    response = TestClient(app).post(path + (f'?{name}=0' if location == 'query' else ''),
        json={**body, **({name: 0} if location == 'body' else {})})
    assert response.status_code == 422
    assert name in response.json()['detail']


@pytest.mark.parametrize('function,args', [
    (evidence.build_package, ()), (evidence.collect, ('s', 'p')),
    (evidence.search, ('s', 'q', {})), (evidence.run_collect, ('s', 'p')),
    (cam.describe_cam, ({},)), (cam.run_cam, ({},)),
    (cam.aggregate_opportunities, ({},)), (insight.generate, ({},)),
])
def test_top_level_services_require_values(function, args):
    with pytest.raises(TypeError):
        function(*args)


def test_all_consumed_groups_are_pinned_and_combo_remains_unused():
    from app.services.session_config import session_config
    registry.start_session('old')
    changes = dict(alpha=.2, k_scan_range={'min': 2, 'max': 4}, edge_percentile=60,
        alpha_known_penalty=.8, beta_rarity_bonus=.6, coverage_min={'required': 6, 'total': 6},
        lexical_overlap_min=.9, speculation_max=.1, satisfaction_min_n=2, combo_rarity_threshold=.8)
    before = session_config('old')
    registry.registry.edit('constants', changes)
    registry.start_session('new')
    after = session_config('new')
    for group in ('training', 'clustering', 'evidence', 'insight', 'opportunities'):
        assert getattr(session_config('old'), group) == getattr(before, group)
        for key, value in getattr(after, group).items():
            assert value == changes[key]
    assert 'combo_rarity_threshold' not in set().union(*(getattr(after, g) for g in
        ('training', 'clustering', 'evidence', 'insight', 'opportunities', 'cam')))
    old_cal = conformal.calibrate([i / 100 for i in range(100)], [1] * 100, **before.training)
    new_cal = conformal.calibrate([i / 100 for i in range(100)], [1] * 100, **after.training)
    assert old_cal['escalate_threshold'] != new_cal['escalate_threshold']
    quotes = [{'doc_id': 'd', 'quote': 'a b'}]
    assert cam.grade_cell({'text': 'a b c'}, quotes, **before.insight)['grade'] == 'confirmed'
    assert cam.grade_cell({'text': 'a b c'}, quotes, **after.insight)['grade'] == 'inferred'


def test_cam_executes_pinned_prompts_and_records_used_constants(monkeypatch, golden_evidence, golden_cam):
    import json
    from app.services.session_config import session_config
    package = golden_evidence()
    registry.start_session('old')
    old = session_config('old')
    prompts = []
    raw = json.dumps({'columns': [dict(col, keywords=[], artifacts=[], sentiment=None, opportunity=None)
                                  for col in golden_cam()['columns']]})
    # Both describe and retry must reach the actual LLM boundary.
    replies = iter(['invalid', raw, 'invalid', raw, 'invalid', raw])
    def llm(prompt, **kwargs):
        prompts.append(prompt)
        return next(replies)
    monkeypatch.setattr(cam, 'call_claude', llm)
    a = cam.describe_cam(package, **old.cam)
    template = registry.registry.prompts()['items']['cam.describe']['template']
    registry.registry.edit('prompts', {'cam.describe': 'NEW\n' + template, 'cam.retry': '\nNEW RETRY {input_1}'})
    registry.registry.edit('constants', {'lexical_overlap_min': 1, 'speculation_max': 0, 'satisfaction_min_n': 1})
    registry.start_session('new')
    b = cam.describe_cam(package, **session_config('old').cam)
    c = cam.describe_cam(package, **session_config('new').cam)
    assert a['constants'] == b['constants'] == dict(lexical_overlap_min=.4, speculation_max=.3, satisfaction_min_n=20)
    assert a['grades'] == b['grades']
    assert c['constants'] == dict(lexical_overlap_min=1, speculation_max=0, satisfaction_min_n=1)
    assert prompts[0] == prompts[2] and prompts[1] == prompts[3]
    assert prompts[4].startswith('NEW\n') and '\nNEW RETRY ' in prompts[5]
    assert cam.aggregate_opportunities(a, **old.opportunities)['columns'][0]['satisfaction'] is None
    assert cam.aggregate_opportunities(c, **session_config('new').opportunities)['columns'][0]['satisfaction'] is not None


def test_clustering_uses_pinned_scan_and_edge(monkeypatch, golden_classified):
    from app.services import clustering
    from app.services.session_config import session_config
    registry.start_session('old')
    old = session_config('old')
    records = golden_classified()['records']
    first = clustering._build_result(records, 'old', {}, **old.clustering)
    registry.registry.edit('constants', {'k_scan_range': {'min': 3, 'max': 3}, 'edge_percentile': 60})
    registry.start_session('new')
    again = clustering._build_result(records, 'old', {}, **session_config('old').clustering)
    new = clustering._build_result(records, 'new', {}, **session_config('new').clustering)
    assert first['clusters'] == again['clusters']
    assert len(first['k_scan']) > 1 and len(new['k_scan']) == 1
    assert all(c['band_thresholds']['edge']['percentile'] == 60 for c in new['clusters'])
    assert all(c['band_thresholds']['edge']['percentile'] == 90 for c in first['clusters'])
    assert any(a['band_thresholds']['edge']['distance'] > b['band_thresholds']['edge']['distance']
               for a, b in zip(first['clusters'], new['clusters']))


@pytest.mark.parametrize('path,body', [('/train', {'sid': 'legacy'}),
    ('/cluster', {'sid': 'legacy'}), ('/api/cam/describe', {'sid': 'legacy', 'persona_id': 'p'}),
    ('/api/evidence/collect', {'sid': 'legacy', 'persona_id': 'p'})])
def test_missing_snapshot_rejected_before_job_creation(monkeypatch, path, body):
    from app.routers import training, clustering, evidence as er, cam as cr
    from app.jobs.manager import job_manager
    app = FastAPI()
    for module in (training, clustering, er, cr):
        app.include_router(module.router)
    monkeypatch.setattr(job_manager, 'set', lambda *a, **k: pytest.fail('job must not start'))
    assert TestClient(app).post(path, json=body).status_code == 409
