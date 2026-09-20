"""Real routes and local disk CAS; hooks only schedule pre-write interleavings."""
import argparse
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
    # Only pytest test modules/conftest in backend/tests may inject raw writes.
    # Helpers, maintenance modules and package initializers remain production
    # candidates even when no modeled deployment entrypoint imports them.
    # Explicit infrastructure/cache names only; do not skip arbitrary hidden
    # directories, tests, docs, resources, frontend, or new root packages.
    excluded_names = {'venv', '.venv', 'node_modules', '__pycache__', '.tmp',
                      '.git', '.pytest_cache', '.mypy_cache', '.ruff_cache'}
    paths = []
    for directory, dirs, files in os.walk(root):
        relative = Path(directory).relative_to(root)
        dirs[:] = [d for d in dirs if d not in excluded_names]
        for name in files:
            if not name.endswith('.py'):
                continue
            if (relative.is_relative_to('backend/tests')
                    and (name.startswith('test_') or name == 'conftest.py')):
                continue
            paths.append(Path(directory) / name)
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
    if not parts:  # The import root itself is not a named module.
        return []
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


def _unsupported(detail):
    raise AssertionError(
        f'배포 해석 미지원: {detail}; 해당 설정을 제거하거나 실행 경로 분석을 확장하고 회귀 검증하라')


def _gunicorn_app(tokens, root):
    # Contract: every accepted execution-affecting option must be modeled.
    # Config files are executable Python entrypoints, and chdir/pythonpath/env
    # alter resolution. We reject them rather than accepting untraversed roots.
    class Parser(argparse.ArgumentParser):
        def error(self, message):
            _unsupported(f'Gunicorn CLI: {message}')

    parser = Parser(add_help=False, allow_abbrev=False)
    for flags in [('-w', '--workers'), ('-k', '--worker-class'), ('-b', '--bind'),
                  ('-t', '--timeout'), ('--graceful-timeout',),
                  ('--access-logfile',), ('--error-logfile',), ('--threads',),
                  ('--log-level',), ('--worker-tmp-dir',), ('--keep-alive',),
                  ('--max-requests',), ('--max-requests-jitter',),
                  ('-n', '--name'), ('-p', '--pid')]:
        parser.add_argument(*flags)
    parser.add_argument('--preload', action='store_true')
    parser.add_argument('application')
    args = parser.parse_args(tokens)
    if args.worker_class not in (None, 'uvicorn.workers.UvicornWorker'):
        _unsupported(f'worker-class={args.worker_class} (추가 Python 진입점)')
    # Trust the installed worker only if neither indexed import root can mask
    # its top-level package. Reject directories too (including namespace portions)
    # without trying to emulate import precedence or adding traversal seeds.
    worker_package = 'uvicorn' if args.worker_class else 'gunicorn'
    for base in (root, root / 'backend'):
        for path in (base / f'{worker_package}.py', base / worker_package):
            if path.exists():
                _unsupported(f'로컬 worker 모듈 가리기: {path.relative_to(root)}')
    return args.application


def _deployment_entrypoints(root):
    service = (root / 'scripts/systemd/dcx-backend.service').read_text(encoding='utf-8')
    # Classify by execution semantics, not the current operational values.
    # Unmodeled execution/path changes and unknown directives fail closed.
    pinned = {
        'Type': 'simple', 'User': 'ubuntu', 'Group': 'ubuntu',
        'WorkingDirectory': '/home/ubuntu/dcx_agent/backend',
        'EnvironmentFile': '/home/ubuntu/dcx_agent/.env',
    }
    passive = {
        'Unit': {'Description', 'After'}, 'Install': {'WantedBy'},
        # Scheduling/restart policy and output routing do not select Python code.
        'Service': {'Restart', 'RestartSec', 'StandardOutput', 'StandardError',
                    'SyslogIdentifier'},
    }
    safe_environment = {'TZ', 'LANG', 'LANGUAGE', 'LC_ALL', 'LC_CTYPE',
                        'LC_NUMERIC', 'LC_TIME', 'LC_COLLATE', 'LC_MONETARY',
                        'LC_MESSAGES', 'LC_PAPER', 'LC_NAME', 'LC_ADDRESS',
                        'LC_TELEPHONE', 'LC_MEASUREMENT', 'LC_IDENTIFICATION'}
    section, starts, seen = 'Service', [], set()
    for raw in service.replace('\\\n', ' ').splitlines():
        line = raw.strip()
        if not line or line.startswith(('#', ';')):
            continue
        if line.startswith('[') and line.endswith(']'):
            section = line[1:-1]
            if section not in {'Unit', 'Service', 'Install'}:
                _unsupported(f'systemd section {section}')
            continue
        key, separator, value = line.partition('=')
        key, value = key.strip(), value.strip()
        if not separator:
            _unsupported(f'systemd 구문: {line}')
        if (section, key) in seen and (section, key) != ('Service', 'Environment'):
            _unsupported(f'systemd 중복 지시어 {key}')
        seen.add((section, key))
        if key == 'ExecStart' and section == 'Service':
            try:
                starts.append(shlex.split(value))
            except ValueError as exc:
                _unsupported(f'ExecStart 구문: {exc}')
        elif section == 'Service' and key == 'Environment':
            try:
                assignments = shlex.split(value)
            except ValueError as exc:
                _unsupported(f'Environment 구문: {exc}')
            # An empty assignment resets previous entries, including pinned PATH.
            if not assignments:
                _unsupported('Environment 초기화')
            for assignment in assignments:
                name, equals, setting = assignment.partition('=')
                if not equals or not (
                    name in safe_environment or
                    (name == 'PATH' and setting ==
                     '/home/ubuntu/dcx_agent/backend/venv/bin:/usr/bin')
                ):
                    _unsupported(f'Environment {assignment}')
        elif key in passive.get(section, set()):
            continue
        elif section != 'Service' or key not in pinned or value != pinned[key]:
            _unsupported(f'systemd {section}.{key}={value}')
    if len(starts) != 1 or not starts[0]:
        _unsupported('단일 ExecStart 필요')
    if ('Service', 'WorkingDirectory') not in seen:
        _unsupported('WorkingDirectory 지시어 필수')
    command = starts[0]
    if command[0] not in {'gunicorn', '/home/ubuntu/dcx_agent/backend/venv/bin/gunicorn'}:
        _unsupported(f'ExecStart 실행 파일 {command[0]}')
    application = _gunicorn_app(command[1:], root)
    assert application == 'app.main:app', f'운영 진입점 변경: {application}; {_RECONNECT}'
    # Gunicorn implicitly executes this config even without -c. No config Python
    # entrypoint is supported; rejecting it keeps the complete accepted entrypoint
    # set explicit. Future support must add ALL executed files as traversal seeds.
    for base in (root, root / 'backend'):
        if (base / 'gunicorn.conf.py').exists():
            _unsupported(f'자동 실행 설정 파일 {base / "gunicorn.conf.py"}')
    # The pinned external EnvironmentFile and installed worker are trusted deploy
    # inputs, not locally verifiable Python sources (see report limitations).
    return ['app.main']


def _assert_local_import_collected(root, sources, candidate):
    # These are the import roots indexed by _module_names. A from-import may
    # name an attribute, so fail only when a corresponding Python file exists.
    relative = Path(*candidate.split('.'))
    for base in (root, root / 'backend'):
        for path in (base / relative.with_suffix('.py'), base / relative / '__init__.py'):
            if path.is_file():
                assert path.relative_to(root) in sources, (
                    f'미수집 로컬 import: {candidate} ({path.relative_to(root)}); {_RECONNECT}')


def _assert_legacy_isolated(root, sources):
    entrypoints = _deployment_entrypoints(root)
    modules = {name: path for path in sources for name in _module_names(path)}
    for entrypoint in entrypoints:
        assert entrypoint in modules, f'{entrypoint}을 찾을 수 없음; {_RECONNECT}'
    pending = [(entrypoint, [entrypoint]) for entrypoint in entrypoints]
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
                _assert_local_import_collected(root, sources, candidate)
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


@pytest.fixture
def guard_repo(tmp_path):
    """Exercise collection on disk without editing concurrently owned sources."""
    files = {
        'backend/app/main.py': '',
        'backend/app/__init__.py': '',
        'workflow.py': 's3.save_json("sessions/old/session.json", {})',
        'scripts/systemd/dcx-backend.service': 'ExecStart=gunicorn app.main:app\n',
    }
    def write(path, text):
        if path == 'scripts/systemd/dcx-backend.service':
            text = '[Service]\nWorkingDirectory=/home/ubuntu/dcx_agent/backend\n' + text
        target = tmp_path / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding='utf-8')
    for path, text in files.items():
        write(path, text)
    return tmp_path, write


@pytest.mark.parametrize('pythonpath', [False, True], ids=['ROOT_PACKAGE_TRANSITIVE', 'ROOT_PACKAGE_WITH_PYTHONPATH'])
def test_root_package_reconnection(guard_repo, pythonpath):
    root, write = guard_repo
    write('backend/app/main.py', 'import review_bridge')
    write('review_bridge/__init__.py', 'import workflow')
    if pythonpath:
        write('scripts/systemd/dcx-backend.service',
              'ExecStart=gunicorn app.main:app --pythonpath /home/ubuntu/dcx_agent\n')
    with pytest.raises(AssertionError, match='배포 해석 미지원:.*--pythonpath' if pythonpath else '레거시 도달 경로:.*review_bridge.*workflow'):
        _assert_legacy_isolated(root, _production_sources(root))


def test_root_package_writer(guard_repo, monkeypatch):
    root, write = guard_repo
    write('review_bridge/__init__.py', 's3.save_json(f"sessions/{sid}/session.json", {})')
    monkeypatch.setitem(globals(), '_REPO', root)
    with pytest.raises(AssertionError, match='review_bridge/__init__.py:1: save_json'):
        test_no_direct_session_body_writes()


def test_gunicorn_options_before_app(guard_repo):
    root, write = guard_repo
    write('scripts/systemd/dcx-backend.service',
          'ExecStart=gunicorn --workers 2 app.main:app\n')
    _assert_legacy_isolated(root, _production_sources(root))


@pytest.mark.parametrize('case,path,source,main', [
    ('SERVICE_WRITE', 'backend/app/services/probe.py', 's3.save_json("sessions/x/session.json", {})', ''),
    ('ROOT_WRITE', 'probe.py', 's3.save_json("sessions/x/session.json", {})', ''),
    ('SCRIPTS_WRITE', 'scripts/probe.py', 's3.save_json("sessions/x/session.json", {})', ''),
    ('DELETE', 'backend/app/services/probe.py', 's3.delete_object("sessions/x/session.json")', ''),
    ('DIRECT_IMPORT', 'backend/app/main.py', 'import workflow', 'import workflow'),
    ('TRANSITIVE_IMPORT', 'backend/app/services/probe.py', 'import workflow', 'from app.services import probe'),
    ('ENTRYPOINT_WORKFLOW', 'scripts/systemd/dcx-backend.service', 'ExecStart=gunicorn workflow:app\n', ''),
], ids=lambda value: value if value.isupper() else None)
def test_round_one_regressions(guard_repo, monkeypatch, case, path, source, main):
    root, write = guard_repo
    write('backend/app/main.py', main)
    write(path, source)
    monkeypatch.setitem(globals(), '_REPO', root)
    message = '직접 본문 쓰기' if case.endswith('WRITE') or case == 'DELETE' else _RECONNECT
    with pytest.raises(AssertionError, match=message):
        test_no_direct_session_body_writes()


@pytest.mark.parametrize('path', ['backend/tests/probe.py', 'review_bridge/__init__.py'])
def test_uncollected_local_import_fails(guard_repo, path):
    root, write = guard_repo
    module = 'backend.tests.probe' if path.startswith('backend') else 'review_bridge'
    write('backend/app/main.py', f'import {module}')
    write(path, '')
    sources = _production_sources(root)
    sources.pop(Path(path), None)  # Also simulate a future collector regression.
    with pytest.raises(AssertionError, match='미수집 로컬 import:'):
        _assert_legacy_isolated(root, sources)


def test_collection_scope(guard_repo):
    root, write = guard_repo
    included = ['__init__.py', 'new_package/__init__.py', 'new_package/nested/writer.py',
                'namespace/bridge.py', 'docs/example.py', 'frontend/tool.py',
                'resources/tests/fixture.py', '.local/utility.py', 'scripts/tests/tool.py',
                'backend/tests/fixture.py', 'backend/tests/__init__.py']
    excluded = ['backend/tests/test_fixture.py', 'backend/tests/conftest.py',
                'venv/lib/tool.py', '.venv/lib/tool.py',
                'frontend/node_modules/pkg/tool.py', 'new_package/__pycache__/tool.py',
                '.tmp/probe.py', 'backend/.tmp/probe.py', 'backend/venv/tool.py']
    for path in included + excluded:
        write(path, 'this is invalid python' if path in excluded else '')
    sources = _production_sources(root)
    assert all(Path(path) in sources for path in included)
    assert all(Path(path) not in sources for path in excluded)
    _assert_legacy_isolated(root, sources)


def test_namespace_package_reconnection(guard_repo):
    root, write = guard_repo
    write('backend/app/main.py', 'from review_namespace import bridge')
    write('review_namespace/bridge.py', 'import workflow')
    with pytest.raises(AssertionError, match='레거시 도달 경로:'):
        _assert_legacy_isolated(root, _production_sources(root))


@pytest.mark.parametrize('command', [
    'gunicorn --workers=2 --preload app.main:app',
    'gunicorn -w2 app.main:app --bind 127.0.0.1:8000',
    'gunicorn \\\n --workers 2 \\\n app.main:app',
])
def test_gunicorn_supported_syntax(guard_repo, command):
    root, write = guard_repo
    write('scripts/systemd/dcx-backend.service',
          '# ExecStart=gunicorn workflow:app\nExecStart=' + command + '\n')
    _assert_legacy_isolated(root, _production_sources(root))


@pytest.mark.parametrize('command', [
    'gunicorn --workers 2 workflow:app',
    'gunicorn --unknown app.main:app',
    'gunicorn --workers',
    'gunicorn app.main:app workflow:app',
])
def test_gunicorn_invalid_or_changed_entrypoint(guard_repo, command):
    root, write = guard_repo
    write('scripts/systemd/dcx-backend.service', 'ExecStart=' + command + '\n')
    with pytest.raises(AssertionError, match='운영 진입점 변경:|배포 해석 미지원:'):
        _assert_legacy_isolated(root, _production_sources(root))


@pytest.mark.parametrize('case', [
    'EXECSTARTPRE_EXCLUDED_WRITER', 'CONFIG_EXCLUDED_WRITER',
    'CONFIG_STATIC_LEGACY', 'PYTHONPATH_NAMESPACE_LEGACY',
    'CHDIR_SHADOW_APP', 'ENV_PYTHONPATH',
])
def test_round_three_execution_paths(guard_repo, monkeypatch, case):
    root, write = guard_repo
    command = 'gunicorn app.main:app'
    extra = ''
    writer = 's3.save_json("sessions/x/session.json", {})'
    if case == 'EXECSTARTPRE_EXCLUDED_WRITER':
        write('backend/tests/maintenance.py', writer)
        extra = 'ExecStartPre=/usr/bin/python backend/tests/maintenance.py\n'
    elif case.startswith('CONFIG_'):
        path = 'backend/tests/deploy.py' if case == 'CONFIG_EXCLUDED_WRITER' else 'deploy.py'
        write(path, writer if case == 'CONFIG_EXCLUDED_WRITER' else 'import workflow')
        command += ' -c ' + path
    elif case in {'PYTHONPATH_NAMESPACE_LEGACY', 'ENV_PYTHONPATH'}:
        write('backend/app/main.py', 'from bridge import link')
        write('resources/lib/bridge/link.py', 'import workflow')
        if case == 'ENV_PYTHONPATH':
            extra = 'Environment="PYTHONPATH=' + str(root / 'resources/lib') + '"\n'
        else:
            command += ' --pythonpath ' + str(root / 'resources/lib')
    else:
        write('resources/shadow/app/main.py', 'import workflow')
        command += ' --chdir ' + str(root / 'resources/shadow')
    write('scripts/systemd/dcx-backend.service', extra + 'ExecStart=' + command + '\n')
    monkeypatch.setitem(globals(), '_REPO', root)
    with pytest.raises(AssertionError, match='배포 해석 미지원:') as rejection:
        test_no_direct_session_body_writes()
    assert _RECONNECT not in str(rejection.value)


@pytest.mark.parametrize('directive', [
    'ExecStartPost=/usr/bin/python maintenance.py',
    'ExecStop=/usr/bin/python maintenance.py',
    'ExecCondition=/usr/bin/python maintenance.py',
    'ExecReload=/usr/bin/python maintenance.py',
    'ExecStart=gunicorn app.main:app',
    'Environment="GUNICORN_CMD_ARGS=-c deploy.py"',
    'EnvironmentFile=/tmp/other.env',
    'WorkingDirectory=/tmp/shadow',
    'RootDirectory=/tmp/shadow',
    'PassEnvironment=PYTHONPATH',
])
def test_service_unsupported_execution_directives(guard_repo, directive):
    root, write = guard_repo
    write('scripts/systemd/dcx-backend.service',
          '[Service]\nExecStart=gunicorn app.main:app\n' + directive + '\n')
    with pytest.raises(AssertionError, match='배포 해석 미지원:') as rejection:
        _assert_legacy_isolated(root, _production_sources(root))
    assert _RECONNECT not in str(rejection.value)


@pytest.mark.parametrize('option', [
    '--config=deploy.py', '-cdeploy.py', '--pythonpath=resources/lib',
    '--chdir=resources', '--env PYTHONPATH=resources/lib',
    '-ePYTHONPATH=resources/lib', '--worker-class custom.Worker',
    '--unknown-option', '--reload',
])
def test_unmodeled_gunicorn_options_fail_closed(guard_repo, option):
    root, write = guard_repo
    write('scripts/systemd/dcx-backend.service', 'ExecStart=gunicorn app.main:app ' + option)
    with pytest.raises(AssertionError, match='배포 해석 미지원:') as rejection:
        _assert_legacy_isolated(root, _production_sources(root))
    assert _RECONNECT not in str(rejection.value)


@pytest.mark.parametrize('path', ['gunicorn.conf.py', 'backend/gunicorn.conf.py'])
def test_implicit_config_is_rejected(guard_repo, path):
    root, write = guard_repo
    write(path, 'import workflow')
    with pytest.raises(AssertionError, match='자동 실행 설정 파일'):
        _assert_legacy_isolated(root, _production_sources(root))


@pytest.mark.parametrize('base,shadow', [
    ('backend', 'uvicorn/workers.py'), ('backend', 'uvicorn.py'),
    ('', 'uvicorn/__init__.py'), ('', 'uvicorn/workers.py'),
])
def test_round_four_worker_shadow(guard_repo, monkeypatch, base, shadow):
    root, write = guard_repo
    write('scripts/systemd/dcx-backend.service',
          'ExecStart=gunicorn app.main:app -k uvicorn.workers.UvicornWorker\n')
    if shadow == 'uvicorn/workers.py' and base == 'backend':
        write('backend/uvicorn/__init__.py', '')
    write(str(Path(base) / shadow),
          'import tests.maintenance\nclass UvicornWorker: pass\n')
    write('backend/tests/maintenance.py',
          'from app.services import s3\ns3.save_json("sessions/x/session.json", {})')
    monkeypatch.setitem(globals(), '_REPO', root)
    for guard in (test_legacy_workflow_is_isolated, test_no_direct_session_body_writes):
        with pytest.raises(AssertionError, match='로컬 worker 모듈'):
            guard()


@pytest.mark.parametrize('path', [
    'backend/tests/maintenance.py', 'backend/tests/__init__.py',
    'backend/tests/helpers/writer.py',
])
def test_round_four_non_test_writer(guard_repo, monkeypatch, path):
    root, write = guard_repo
    write(path, 's3.save_json("sessions/x/session.json", {})')
    monkeypatch.setitem(globals(), '_REPO', root)
    with pytest.raises(AssertionError, match='직접 본문 쓰기'):
        test_no_direct_session_body_writes()


def test_round_four_missing_working_directory(guard_repo):
    root, write = guard_repo
    service = root / 'scripts/systemd/dcx-backend.service'
    deployed = (_REPO / 'scripts/systemd/dcx-backend.service').read_text()
    service.write_text('\n'.join(line for line in deployed.splitlines()
                                 if not line.startswith('WorkingDirectory=')))
    with pytest.raises(AssertionError, match='WorkingDirectory.*필수'):
        _deployment_entrypoints(root)


@pytest.mark.parametrize('directive', [
    'Environment="TZ=Asia/Seoul"', 'RestartSec=5',
    'StandardOutput=append:/var/log/dcx.log',
    'Environment="LANG=ko_KR.UTF-8" "LC_TIME=ko_KR.UTF-8"',
])
def test_round_four_operational_settings(guard_repo, directive):
    root, write = guard_repo
    deployed = (_REPO / 'scripts/systemd/dcx-backend.service').read_text()
    key = directive.split('=', 1)[0]
    if key == 'Environment':
        deployed = deployed.replace('[Service]', '[Service]\n' + directive)
    else:
        deployed = '\n'.join(directive if line.startswith(key + '=') else line
                             for line in deployed.splitlines())
    (root / 'scripts/systemd/dcx-backend.service').write_text(deployed)
    _assert_legacy_isolated(root, _production_sources(root))


@pytest.mark.parametrize('value', [
    'PYTHONPATH=/tmp/shadow', 'PYTHONHOME=/tmp/shadow',
    'GUNICORN_CMD_ARGS=-c deploy.py', 'LD_PRELOAD=/tmp/shadow.so',
    'PATH=/tmp/shadow', 'TZ=Asia/Seoul PYTHONPATH=/tmp/shadow',
])
def test_round_four_execution_environment(guard_repo, value):
    root, write = guard_repo
    write('scripts/systemd/dcx-backend.service',
          f'Environment={value}\nExecStart=gunicorn app.main:app\n')
    with pytest.raises(AssertionError, match='배포 해석 미지원:.*Environment'):
        _deployment_entrypoints(root)


@pytest.mark.parametrize('path', [
    'backend/tests/test_fixture.py', 'backend/tests/conftest.py',
    'backend/tests/nested/test_race.py',
])
def test_round_four_test_writers_exempt(guard_repo, monkeypatch, path):
    root, write = guard_repo
    write(path, 's3.save_json("sessions/x/session.json", {})')
    monkeypatch.setitem(globals(), '_REPO', root)
    test_no_direct_session_body_writes()
