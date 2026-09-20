"""Real routes and local disk CAS; hooks only schedule pre-write interleavings."""
import ast
import os
from pathlib import Path
import re
import shlex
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


# Architecture guards intentionally run in pytest, the repository's actual gate.
# This is NOT a proof that every possible writer follows the protocol: variables,
# custom wrappers/aliases, runtime code generation and computed keys can evade it.
# We inspect literal/f-string keys at known mutation calls, not reads or docstrings.
_REPO = Path(__file__).resolve().parents[2]
_PROTOCOL = Path('backend/app/services/session_body.py')
_LEGACY = Path('workflow.py')
_RECONNECT = '재연결 전에 session_body 규약을 적용하라'
_MUTATIONS = {
    'save_json', 'save_json_cas', 'save_jsonl', 'put_object', 'delete_object',
    'delete_objects', 'copy_object', 'upload_file', 'upload_fileobj',
}


def _production_sources(root):
    # Only this test tree is exempt: legacy-session fixtures and deliberate race
    # injection require raw writes. Do not exclude arbitrary directories named
    # "tests" elsewhere; new backend/script/root Python sources must be checked.
    excluded = {Path('backend/tests'), Path('backend/venv'), Path('backend/.tmp')}
    paths = list(root.glob('*.py'))
    for base in ('backend', 'scripts'):
        for directory, dirs, files in os.walk(root / base):
            relative = Path(directory).relative_to(root)
            dirs[:] = [d for d in dirs if d != '__pycache__'
                       and relative / d not in excluded]
            paths.extend(Path(directory) / f for f in files if f.endswith('.py'))
    return {p.relative_to(root): ast.parse(p.read_text(encoding='utf-8'), filename=str(p))
            for p in sorted(paths)}


def _literal_key(node):
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        return ''.join(v.value if isinstance(v, ast.Constant) else '{sid}'
                       for v in node.values)
    return ''


def _direct_body_writes(tree):
    found = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        name = getattr(node.func, 'attr', getattr(node.func, 'id', ''))
        if name not in _MUTATIONS:
            continue
        # Keyword keys, positional wrapper keys and bulk-delete literal payloads.
        # Looking through arguments also catches literal .format()/percent keys.
        arguments = [*node.args, *(kw.value for kw in node.keywords)]
        if any(re.fullmatch(r'sessions/[^/]+/session\.json', _literal_key(part))
               for arg in arguments for part in ast.walk(arg)):
            found.append((node.lineno, name))
    return found


def _module_names(path):
    parts = list(path.with_suffix('').parts)
    if parts[-1] == '__init__':
        parts.pop()
    names = ['.'.join(parts)]
    if parts[0] == 'backend':
        names.append('.'.join(parts[1:]))
    return names


def _imports(tree, module, is_package):
    # Conservative: include imports in functions, TYPE_CHECKING and dead branches.
    # Follow local transitive/relative imports and package initializers. Literal
    # import_module/__import__ calls are included. Computed dynamic imports,
    # exec/runpy/file loaders, sys.path tricks and external packages are not a
    # complete Python import model and may evade this static isolation guard.
    package = module.split('.') if is_package else module.split('.')[:-1]
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            yield from (alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            base = node.module or ''
            if node.level:
                base = '.'.join(package[:len(package) - node.level + 1]
                                + ([base] if base else []))
            yield base
            yield from (f'{base}.{alias.name}' for alias in node.names if alias.name != '*')
        elif isinstance(node, ast.Call):
            name = getattr(node.func, 'attr', getattr(node.func, 'id', ''))
            if name in {'import_module', '__import__'} and node.args:
                target = _literal_key(node.args[0])
                if target and not target.startswith('.'):
                    yield target


def _assert_legacy_isolated(root, sources):
    service = (root / 'scripts/systemd/dcx-backend.service').read_text(encoding='utf-8')
    logical_lines = service.replace('\\\n', ' ').splitlines()
    starts = [shlex.split(line.strip().split('=', 1)[1])
              for line in logical_lines if line.strip().startswith('ExecStart=')]
    assert (len(starts) == 1 and len(starts[0]) > 1
            and Path(starts[0][0]).name == 'gunicorn'
            and starts[0][1] == 'app.main:app'), f'운영 진입점 변경: {starts}; {_RECONNECT}'
    modules = {name: path for path in sources for name in _module_names(path)}
    assert 'app.main' in modules, f'app.main을 찾을 수 없음; {_RECONNECT}'
    pending = [('app.main', ['app.main'])]
    seen = set()
    while pending:
        module, chain = pending.pop()
        if module in seen:
            continue
        seen.add(module)
        path = modules[module]
        assert path != _LEGACY, f'레거시 도달 경로: {" -> ".join(chain)}; {_RECONNECT}'
        targets = list(_imports(sources[path], module, path.name == '__init__.py'))
        # Importing app.main also executes app/__init__.py.
        targets.extend('.'.join(module.split('.')[:i])
                       for i in range(1, len(module.split('.'))))
        for target in targets:
            for i in range(1, len(target.split('.')) + 1):
                candidate = '.'.join(target.split('.')[:i])
                if candidate in modules and candidate not in seen:
                    pending.append((candidate, [*chain, candidate]))


def test_legacy_workflow_is_isolated():
    _assert_legacy_isolated(_REPO, _production_sources(_REPO))


def test_no_direct_session_body_writes():
    sources = _production_sources(_REPO)
    # workflow.py is never an unconditional allowlist entry. Its raw mutations
    # are tolerated only after BOTH deployment and reachability checks pass.
    _assert_legacy_isolated(_REPO, sources)
    violations = [f'{path}:{line}: {name}'
                  for path, tree in sources.items()
                  if path not in {_PROTOCOL, Path('backend/app/services/s3.py')}
                  for line, name in _direct_body_writes(tree) if path != _LEGACY]
    assert not violations, 'session_body 규약 밖 직접 본문 쓰기:\n' + '\n'.join(violations)


@pytest.mark.parametrize('call', [
    's3.save_json(f"sessions/{sid}/session.json", {})',
    'save_json_cas("sessions/fixed/session.json", {}, None)',
    's3.put_object(Key=f"sessions/{sid}/session.json", Body=b"{}")',
    'delete_object(f"sessions/{sid}/session.json")',
    's3.delete_objects(Delete={"Objects": [{"Key": "sessions/x/session.json"}]})',
])
def test_body_guard_detects_mutation_literals(call):
    assert _direct_body_writes(ast.parse(call))


@pytest.mark.parametrize('call', [
    's3.get_object(Key=f"sessions/{sid}/session.json")',
    'load_json(f"sessions/{sid}/session.json")',
    's3.load_json_versioned(f"sessions/{sid}/session.json")',
    's3.save_json(f"sessions/{sid}/registry.json", {})',
])
def test_body_guard_permits_reads_and_sidecars(call):
    assert not _direct_body_writes(ast.parse(call))


@pytest.mark.parametrize('main,bridge', [
    ('import workflow', ''),
    ('from app.services import guard_bridge', 'import workflow'),
    ('from .services import guard_bridge', 'from workflow import app'),
    ('import app.services.guard_bridge', 'import importlib; importlib.import_module("workflow")'),
    ('from app.services import guard_bridge', '__import__("workflow")'),
])
def test_isolation_guard_rejects_reconnection(main, bridge):
    sources = _production_sources(_REPO)
    sources[Path('backend/app/main.py')] = ast.parse(main)
    sources[Path('backend/app/services/guard_bridge.py')] = ast.parse(bridge)
    with pytest.raises(AssertionError, match=_RECONNECT):
        _assert_legacy_isolated(_REPO, sources)


def test_isolation_guard_follows_package_initializer():
    sources = _production_sources(_REPO)
    sources[Path('backend/app/__init__.py')] = ast.parse('import workflow')
    with pytest.raises(AssertionError, match=_RECONNECT):
        _assert_legacy_isolated(_REPO, sources)
