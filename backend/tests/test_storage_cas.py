"""Strict storage/CAS contract: real local files and offline botocore requests."""
import io
import os
from pathlib import Path

import boto3
from botocore.exceptions import ClientError
from botocore.response import StreamingBody
from botocore.stub import Stubber
import pytest

from app.config import settings
from app.services import s3


def test_local_cas_match_mismatch_create_and_legacy():
    assert s3.load_json_versioned('item.json') == (None, None)
    s3.save_json_cas('item.json', {'n': 1}, None)
    data, token = s3.load_json_versioned('item.json')
    assert data == {'n': 1} and token
    before = s3._local_path('item.json').stat()
    for stale in [None, 'stale']:
        with pytest.raises(s3.StorageConflict):
            s3.save_json_cas('item.json', {'n': 2}, stale)
        assert s3._local_path('item.json').stat() == before
    s3.save_json_cas('item.json', {'n': 2}, token)
    assert s3.load_json_strict('item.json') == {'n': 2}
    s3.save_json('item.json', {'n': 3})
    assert s3.load_json('item.json') == {'n': 3}
    with pytest.raises(s3.StorageConflict):
        s3.save_json_cas('item.json', {}, token)


def test_hash_detects_same_size_same_mtime_replacement():
    s3.save_json('item.json', {'n': 1})
    _, token = s3.load_json_versioned('item.json')
    path = s3._local_path('item.json')
    before = path.stat()
    s3.save_json('item.json', {'n': 2})
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
    assert path.stat().st_size == before.st_size
    with pytest.raises(s3.StorageConflict):
        s3.save_json_cas('item.json', {'n': 3}, token)


@pytest.mark.parametrize('body', ['broken', 'null', '[]', '"text"'])
def test_strict_corruption_is_not_absence(body):
    assert s3.load_json_strict('missing.json') is None
    s3._local_path('bad.json').write_text(body)
    with pytest.raises(ValueError):
        s3.load_json_strict('bad.json')


def test_strict_local_io_and_listing_errors(monkeypatch):
    s3.save_json('items/a.json', {})
    def denied(*args, **kwargs):
        raise PermissionError('denied')
    with monkeypatch.context() as patch:
        patch.setattr(Path, 'read_bytes', denied)
        with pytest.raises(PermissionError):
            s3.load_json_strict('items/a.json')
    with monkeypatch.context() as patch:
        patch.setattr(Path, 'iterdir', denied)
        with pytest.raises(PermissionError):
            s3.list_objects_strict('items/')
    assert s3.list_objects_strict('missing/') == []
    assert s3.list_objects_strict('items/') == [{'Key': 'items/a.json'}]


def test_failed_atomic_replace_preserves_old_value(monkeypatch):
    s3.save_json('a.json', {'n': 1})
    _, version = s3.load_json_versioned('a.json')
    def denied(*args):
        raise OSError('replace failed')
    monkeypatch.setattr(os, 'replace', denied)
    with pytest.raises(OSError):
        s3.save_json_cas('a.json', {'n': 2}, version)
    assert s3.load_json_strict('a.json') == {'n': 1}
    assert list(s3._DATA_DIR.glob('.storage-*')) == [s3._DATA_DIR / '.storage-locks']


@pytest.fixture
def aws(monkeypatch):
    client = boto3.client('s3', region_name='us-east-1',
                          aws_access_key_id='test', aws_secret_access_key='test')
    monkeypatch.setattr(s3, '_USE_LOCAL', False)
    monkeypatch.setattr(s3, 's3', client)
    with Stubber(client) as stub:
        yield stub
        stub.assert_no_pending_responses()
    client.close()


def request(key='item.json'):
    return {'Bucket': settings.s3_bucket, 'Key': key}


def test_s3_etag_and_conditional_request_shapes(aws):
    body = b'{"n": 1}'
    raw = io.BytesIO(body)
    stream = StreamingBody(raw, len(body))
    aws.add_response('get_object', {'Body': stream, 'ETag': '"etag-1"'}, request())
    assert s3.load_json_versioned('item.json') == ({'n': 1}, '"etag-1"')
    assert raw.closed
    aws.add_response('put_object', {}, dict(request(), Body=body, IfMatch='"etag-1"'))
    s3.save_json_cas('item.json', {'n': 1}, '"etag-1"')
    aws.add_response('put_object', {}, dict(request(), Body=body, IfNoneMatch='*'))
    s3.save_json_cas('item.json', {'n': 1}, None)
    aws.add_response('put_object', {}, dict(request(), Body=body))
    s3._s3_save_json('item.json', {'n': 1})


@pytest.mark.parametrize('code,status', [('PreconditionFailed', 412), ('ConditionalRequestConflict', 409)])
@pytest.mark.parametrize('version', [None, '"old"'])
def test_s3_conflict_never_retries_unconditionally(aws, code, status, version):
    condition = {'IfNoneMatch': '*'} if version is None else {'IfMatch': version}
    aws.add_client_error('put_object', service_error_code=code, http_status_code=status,
                         response_meta={'RetryAttempts': 0},
                         expected_params=dict(request(), Body=b'{}', **condition))
    with pytest.raises(s3.StorageConflict):
        s3.save_json_cas('item.json', {}, version)


@pytest.mark.parametrize('code,status', [('NoSuchKey', 404), ('AccessDenied', 403), ('NoSuchBucket', 404), ('InternalError', 500)])
def test_s3_absence_distinct_from_failure(aws, code, status):
    aws.add_client_error('get_object', service_error_code=code, http_status_code=status,
                         expected_params=request())
    if code == 'NoSuchKey':
        assert s3.load_json_versioned('item.json') == (None, None)
    else:
        with pytest.raises(ClientError):
            s3.load_json_versioned('item.json')


def test_s3_unexpected_write_failure_propagates(aws):
    aws.add_client_error('put_object', service_error_code='AccessDenied', http_status_code=403,
                         response_meta={'RetryAttempts': 0},
                         expected_params=dict(request(), Body=b'{}', IfNoneMatch='*'))
    with pytest.raises(ClientError):
        s3.save_json_cas('item.json', {}, None)


def test_s3_listing_paginates_and_propagates_late_failure(aws):
    base = {'Bucket': settings.s3_bucket, 'Prefix': 'items/'}
    first = {'Contents': [{'Key': 'items/a'}], 'IsTruncated': True, 'NextContinuationToken': 'next'}
    aws.add_response('list_objects_v2', first, base)
    aws.add_response('list_objects_v2', {'Contents': [{'Key': 'items/b'}], 'IsTruncated': False},
                     dict(base, ContinuationToken='next'))
    assert s3.list_objects_strict('items/') == [{'Key': 'items/a'}, {'Key': 'items/b'}]
    aws.add_response('list_objects_v2', first, base)
    aws.add_client_error('list_objects_v2', service_error_code='AccessDenied', http_status_code=403,
                         expected_params=dict(base, ContinuationToken='next'))
    with pytest.raises(ClientError):
        s3.list_objects_strict('items/')


def test_s3_session_listing_failure_cannot_initialize(aws):
    from app.services.registry import Registry
    aws.add_client_error('get_object', service_error_code='NoSuchKey', http_status_code=404,
                         expected_params=request('sessions/legacy/registry.json'))
    aws.add_client_error('list_objects_v2', service_error_code='AccessDenied', http_status_code=403,
                         expected_params={'Bucket': settings.s3_bucket, 'Prefix': 'sessions/legacy/'})
    with pytest.raises(ClientError):
        Registry().start_session('legacy')


@pytest.mark.parametrize('body', [b'broken', b'null'])
def test_s3_invalid_json_is_not_absent(aws, body):
    aws.add_response('get_object', {'Body': StreamingBody(io.BytesIO(body), len(body)),
                                    'ETag': '"v1"'}, request())
    with pytest.raises(ValueError):
        s3.load_json_strict('item.json')


def test_s3_body_read_failure_propagates_and_closes(aws):
    class BrokenBody(io.BytesIO):
        def read(self, *args):
            raise OSError('body unavailable')
    body = BrokenBody(b'{}')
    aws.add_response('get_object', {'Body': body, 'ETag': '"v1"'}, request())
    with pytest.raises(OSError, match='body unavailable'):
        s3.load_json_strict('item.json')
    assert body.closed


@pytest.mark.parametrize('reader', ['load_data', 'list_objects', 'list_objects_strict'])
def test_orphan_temporary_is_not_data_or_listed(reader):
    records = [{'id': 'd1'}, {'id': 'd2'}]
    s3.save_jsonl('crawl/s/a.jsonl', records)
    original = s3._local_path('crawl/s/a.jsonl')
    original.with_name('.storage-abc123.tmp').write_bytes(original.read_bytes())
    expected = records if reader == 'load_data' else [{'Key': 'crawl/s/a.jsonl'}]
    assert getattr(s3, reader)('crawl/s/') == expected


@pytest.mark.parametrize('reader', ['load_data', 'list_objects', 'list_objects_strict', 'list_prefixes'])
def test_internal_directories_hidden(reader):
    internal = s3._DATA_DIR / '.storage-locks'
    internal.mkdir(exist_ok=True)
    (internal / 'lock').write_text('{"internal": true}')
    assert getattr(s3, reader)('') == []
    assert getattr(s3, reader)('.storage-locks/') == []


@pytest.mark.parametrize('reader', ['load_json', 'load_json_strict', 'load_json_versioned'])
def test_internal_direct_reads_hidden(reader):
    (s3._DATA_DIR / '.storage-orphan').write_text('{"internal": true}')
    expected = (None, None) if reader == 'load_json_versioned' else None
    assert getattr(s3, reader)('.storage-orphan') == expected


@pytest.mark.parametrize('writer', ['save_json', 'save_jsonl', 'save_json_cas', 'delete_object'])
def test_internal_keys_reserved(writer):
    args = {'save_json': ({},), 'save_jsonl': ([],),
            'save_json_cas': ({}, None), 'delete_object': ()}[writer]
    with pytest.raises(ValueError, match='reserved'):
        getattr(s3, writer)('nested/.storage-artifact', *args)


@pytest.mark.parametrize('writer', ['save_json', 'save_jsonl', 'save_json_cas'])
def test_atomic_replace_preserves_permissions(writer):
    s3.save_json('mode.json', {})
    path = s3._local_path('mode.json')
    path.chmod(0o640)
    _, token = s3.load_json_versioned('mode.json')
    args = {'save_json': ({'n': 2},), 'save_jsonl': ([{'n': 2}],),
            'save_json_cas': ({'n': 2}, token)}[writer]
    getattr(s3, writer)('mode.json', *args)
    assert path.stat().st_mode & 0o777 == 0o640


def test_lock_needs_no_parent_write_permission(monkeypatch):
    original = Path.mkdir
    root = s3._DATA_DIR.resolve()
    def restricted(path, *args, **kwargs):
        if not path.resolve().is_relative_to(root):
            raise PermissionError('data parent is read-only')
        return original(path, *args, **kwargs)
    monkeypatch.setattr(Path, 'mkdir', restricted)
    s3.delete_object('missing.json')
    s3.save_json('item.json', {})
    s3.save_jsonl('items.jsonl', [{}])
    s3.save_json_cas('cas.json', {}, None)
    s3.delete_object('item.json')
    assert not s3._local_path('item.json').exists()
    assert (root / '.storage-locks').is_dir()
    assert all('.storage-' not in item['Key'] for item in s3.list_objects_strict(''))


def test_directory_fsync_failure_reports_applied_write(monkeypatch, caplog):
    import stat
    original = os.fsync
    def fail_directory(fd):
        if stat.S_ISDIR(os.fstat(fd).st_mode):
            raise OSError('directory fsync failed')
        return original(fd)
    monkeypatch.setattr(os, 'fsync', fail_directory)
    s3.save_json_cas('item.json', {'n': 1}, None)
    assert s3.load_json_strict('item.json') == {'n': 1}
    assert 'durability' in caplog.text


def test_s3_applied_put_then_retry_412_is_unknown(monkeypatch):
    from botocore.awsrequest import AWSResponse
    from botocore.config import Config
    from botocore.exceptions import ReadTimeoutError
    client = boto3.client('s3', region_name='us-east-1',
                          aws_access_key_id='test', aws_secret_access_key='test',
                          config=Config(request_checksum_calculation='when_required',
                                        retries={'mode': 'standard', 'total_max_attempts': 2}))
    monkeypatch.setattr(s3, '_USE_LOCAL', False)
    monkeypatch.setattr(s3, 's3', client)
    applied = []
    class Raw:
        def stream(self, *args, **kwargs):
            yield b'<Error><Code>PreconditionFailed</Code></Error>'
    def send(request):
        if not applied:
            applied.append(request.body.read() if hasattr(request.body, 'read') else request.body)
            raise ReadTimeoutError(endpoint_url=request.url)
        return AWSResponse(request.url, 412, {}, Raw())
    monkeypatch.setattr(client._endpoint.http_session, 'send', send)
    try:
        with pytest.raises(RuntimeError) as caught:
            s3.save_json_cas('item.json', {'n': 1}, '"old"')
        assert type(caught.value).__name__ == 'StorageOutcomeUnknown'
        assert not isinstance(caught.value, s3.StorageConflict)
        assert caught.value.__cause__.response['ResponseMetadata']['RetryAttempts'] == 1
        assert applied == [b'{"n": 1}']
    finally:
        client.close()


@pytest.mark.parametrize('metadata', [{}, {'RetryAttempts': 1}])
@pytest.mark.parametrize('code,status', [('PreconditionFailed', 412), ('ConditionalRequestConflict', 409)])
def test_s3_uncertain_condition_failure(aws, metadata, code, status):
    aws.add_client_error('put_object', service_error_code=code, http_status_code=status,
                         response_meta=metadata,
                         expected_params=dict(request(), Body=b'{}', IfNoneMatch='*'))
    with pytest.raises(s3.StorageOutcomeUnknown):
        s3.save_json_cas('item.json', {}, None)


def test_s3_transport_failure_is_unknown(monkeypatch):
    from botocore.exceptions import ReadTimeoutError
    class Client:
        def put_object(self, **kwargs):
            raise ReadTimeoutError(endpoint_url='https://offline.test')
    monkeypatch.setattr(s3, '_USE_LOCAL', False)
    monkeypatch.setattr(s3, 's3', Client())
    with pytest.raises(s3.StorageOutcomeUnknown):
        s3.save_json_cas('item.json', {}, None)


def test_file_fsync_failure_preserves_old_value(monkeypatch):
    s3.save_json('item.json', {'n': 1})
    def fail(fd):
        raise OSError('file fsync failed')
    monkeypatch.setattr(os, 'fsync', fail)
    with pytest.raises(OSError, match='file fsync failed'):
        s3.save_json('item.json', {'n': 2})
    assert s3.load_json_strict('item.json') == {'n': 1}


def test_inflight_temporary_hidden_before_replace(monkeypatch):
    old = [{'id': 'old'}]
    s3.save_jsonl('crawl/s/a.jsonl', old)
    replace = os.replace
    def inspect_then_replace(source, destination):
        temporary = Path(source)
        assert temporary.parent == destination.parent
        assert temporary.read_text() == '{"id": "new"}'
        assert s3.load_data('crawl/s/') == old
        expected = [{'Key': 'crawl/s/a.jsonl'}]
        assert s3.list_objects('crawl/s/') == expected
        assert s3.list_objects_strict('crawl/s/') == expected
        key = str(temporary.relative_to(s3._DATA_DIR))
        assert s3.load_data(key) == []
        assert s3.list_objects(key) == []
        assert s3.list_objects_strict(key) == []
        assert s3.load_json(key) is None
        assert s3.load_json_strict(key) is None
        replace(source, destination)
    monkeypatch.setattr(os, 'replace', inspect_then_replace)
    s3.save_jsonl('crawl/s/a.jsonl', [{'id': 'new'}])
    assert s3.load_data('crawl/s/') == [{'id': 'new'}]


class MemoryS3:
    """Offline imported objects, with one result per paginator page."""
    def __init__(self, keys):
        self.objects = {key: b'{"internal": true}' for key in keys}
        self.calls = []

    def get_object(self, **kwargs):
        self.calls.append(('get', kwargs))
        return {'Body': io.BytesIO(self.objects[kwargs['Key']]), 'ETag': '"v"'}

    def list_objects_v2(self, **kwargs):
        self.calls.append(('list', kwargs))
        prefix = kwargs['Prefix']
        keys = sorted(key for key in self.objects if key.startswith(prefix))
        if kwargs.get('Delimiter'):
            prefixes = sorted({prefix + key[len(prefix):].split('/')[0] + '/'
                               for key in keys if '/' in key[len(prefix):]})
            return {'CommonPrefixes': [{'Prefix': p} for p in prefixes]}
        return {'Contents': [{'Key': key} for key in keys]}

    def get_paginator(self, name):
        assert name == 'list_objects_v2'
        return self

    def paginate(self, **kwargs):
        for field, values in self.list_objects_v2(**kwargs).items():
            for value in values:
                yield {field: [value]}

    def put_object(self, **kwargs):
        self.calls.append(('put', kwargs))
        self.objects[kwargs['Key']] = kwargs['Body']

    def delete_object(self, **kwargs):
        self.calls.append(('delete', kwargs))
        self.objects.pop(kwargs['Key'], None)


@pytest.fixture
def memory_s3(monkeypatch):
    client = MemoryS3(['x/.storage-orphan', 'x/.storage-locks/a.json'])
    monkeypatch.setattr(s3, '_USE_LOCAL', False)
    monkeypatch.setattr(s3, 's3', client)
    return client


@pytest.mark.parametrize('reader,key,expected', [
    ('_s3_load_data', 'x/', []),
    ('_s3_list_objects', 'x/', []),
    ('_s3_list_prefixes', 'x/', []),
    ('load_json_strict', 'x/.storage-orphan', None),
    ('load_json_versioned', 'x/.storage-orphan', (None, None)),
    ('list_objects_strict', 'x/', []),
])
def test_s3_review_six_exposures(memory_s3, reader, key, expected):
    actual = getattr(s3, reader)(key)
    print(f'{reader} -> {actual!r}')
    assert actual == expected


@pytest.mark.parametrize('key,reserved', [
    ('.storage-root/a.json', True),
    ('x/.storage-middle/a.json', True),
    ('x/.storage-orphan', True),
    ('x/.storage-', True),
    ('x/ordinary/a.json', False),
    ('x/a.storage-file.json', False),
    ('x/.storage/a.json', False),
    ('x/.Storage-name/a.json', False),
])
@pytest.mark.parametrize('operation', [
    'load_data', 'load_json', 'list_objects', 'list_prefixes',
    'load_json_strict', 'load_json_versioned', 'list_objects_strict',
    'list_prefixes_strict', 'save_json', 'save_jsonl', 'delete_object',
    'save_json_cas',
])
def test_reserved_contract_backend_parity(monkeypatch, key, reserved, operation):
    # Exercise actual import-time public bindings in independent module namespaces.
    import importlib.util
    outcomes = []
    for local in (True, False):
        client = MemoryS3([key])
        path = s3._local_path(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(client.objects[key])
        with monkeypatch.context() as patch:
            patch.setattr(settings, 'storage', 'local' if local else 's3')
            patch.setattr(boto3, 'client', lambda *args, **kwargs: client)
            spec = importlib.util.spec_from_file_location('storage_contract_backend', s3.__file__)
            backend = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(backend)
            args = {'save_json': ({},), 'save_jsonl': ([],),
                    'delete_object': (), 'save_json_cas': ({}, 'stale')}.get(operation, ())
            if operation == 'save_json_cas' and not reserved:
                args = ({}, backend.load_json_versioned(key)[1])
            client.calls.clear()
            if args or operation == 'delete_object':
                if reserved:
                    with pytest.raises(ValueError, match='reserved'):
                        getattr(backend, operation)(key, *args)
                    assert path.read_bytes() == b'{"internal": true}'
                    assert client.calls == []
                    outcomes.append('rejected')
                else:
                    getattr(backend, operation)(key, *args)
                    outcomes.append('accepted')
            else:
                result = getattr(backend, operation)(key)
                if operation == 'load_json_versioned':
                    result = result[0]
                if operation in {'list_prefixes', 'list_prefixes_strict'} and not reserved:
                    result = getattr(backend, operation)('x/' if key.startswith('x/') else '')
                outcomes.append(bool(result))
                if operation not in {'list_prefixes', 'list_prefixes_strict'} or reserved:
                    assert bool(result) is (not reserved)
                if reserved:
                    assert client.calls == []
    assert outcomes[0] == outcomes[1]


@pytest.mark.parametrize('local', [True, False])
def test_strict_prefix_listing_filters_and_propagates(monkeypatch, local):
    keys = ['x/.storage-locks/a', 'x/a/one', 'x/b/two', 'x/file']
    client = MemoryS3(keys)
    monkeypatch.setattr(s3, '_USE_LOCAL', local)
    monkeypatch.setattr(s3, 's3', client)
    for key in keys:
        path = s3._local_path(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('{}')
    assert s3.list_prefixes_strict('x/') == ['x/a/', 'x/b/']
    assert s3.list_prefixes_strict('missing/') == []
    assert s3.list_prefixes_strict('x/.storage-locks/') == []
    assert s3.list_prefixes_strict('x/file') == []
    def denied(*args, **kwargs):
        raise PermissionError('denied')
    if local:
        monkeypatch.setattr(Path, 'iterdir', denied)
    else:
        def late_failure(**kwargs):
            yield {'CommonPrefixes': [{'Prefix': 'x/a/'}]}
            denied()
        monkeypatch.setattr(client, 'paginate', late_failure)
    with pytest.raises(PermissionError, match='denied'):
        s3.list_prefixes_strict('x/')


@pytest.mark.parametrize('reader', [
    '_s3_load_data', '_s3_list_objects', '_s3_list_prefixes',
    'list_objects_strict', 'list_prefixes_strict',
])
def test_s3_mixed_listing_hides_internal_components(memory_s3, reader):
    memory_s3.objects.update({
        'x/visible/a.json': b'{"visible": true}',
        'x/visible/.storage-nested/a.json': b'{"internal": true}',
    })
    expected = {
        '_s3_load_data': [{'visible': True}],
        '_s3_list_objects': [{'Key': 'x/visible/a.json'}],
        'list_objects_strict': [{'Key': 'x/visible/a.json'}],
        '_s3_list_prefixes': ['x/visible/'],
        'list_prefixes_strict': ['x/visible/'],
    }[reader]
    assert getattr(s3, reader)('x/') == expected
    assert all(not s3._internal_key(args['Key'])
               for call, args in memory_s3.calls if call == 'get')


def test_s3_strict_prefix_request_pagination(aws):
    base = {'Bucket': settings.s3_bucket, 'Prefix': 'x/', 'Delimiter': '/'}
    aws.add_response('list_objects_v2', {
        'CommonPrefixes': [{'Prefix': 'x/.storage-hidden/'}],
        'IsTruncated': True, 'NextContinuationToken': 'next',
    }, base)
    aws.add_response('list_objects_v2', {
        'CommonPrefixes': [{'Prefix': 'x/visible/'}], 'IsTruncated': False,
    }, dict(base, ContinuationToken='next'))
    assert s3.list_prefixes_strict('x/') == ['x/visible/']


@pytest.mark.parametrize('metadata,exception', [
    ({'RetryAttempts': 0}, s3.StorageConflict),
    ({'RetryAttempts': 1}, s3.StorageOutcomeUnknown),
    ({}, s3.StorageOutcomeUnknown),
])
def test_change012_ifmatch_missing_key(aws, metadata, exception):
    aws.add_client_error('put_object', service_error_code='NoSuchKey', http_status_code=404,
                         response_meta=metadata,
                         expected_params=dict(request(), Body=b'{}', IfMatch='"deleted"'))
    with pytest.raises(exception):
        s3.save_json_cas('item.json', {}, '"deleted"')
