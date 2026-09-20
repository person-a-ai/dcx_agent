from contextlib import contextmanager
import fcntl
import hashlib
import json
import stat
import tempfile
import logging
import os
from pathlib import Path

from app.config import settings

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Storage abstraction: S3 vs local filesystem
# Set STORAGE=local in .env to use local disk instead of AWS S3.
# ---------------------------------------------------------------------------

_USE_LOCAL = settings.storage == "local"
_DATA_DIR = Path(settings.local_data_dir)


# ===========================================================================
# Local filesystem implementation
# ===========================================================================

def _local_path(key: str) -> Path:
    """Convert an S3 key to a local file path."""
    return _DATA_DIR / key


def _internal_key(key: str) -> bool:
    # Reserved in every path component: artifacts must never use .storage-*.
    # Both backends reject these names in mutations and hide them in reads.
    return any(part.startswith('.storage-') for part in Path(key).parts)


def _internal_path(path: Path) -> bool:
    return _internal_key(str(path.relative_to(_DATA_DIR)))


def _validate_local_key(key: str) -> None:
    if _internal_key(key):
        raise ValueError(f'Local storage name is reserved: {key}')


def _local_load_data(prefix: str) -> list[dict]:
    """Legacy best-effort read: swallows file-read and per-line JSON failures; returns partial data."""
    if _internal_key(prefix):
        return []
    base = _local_path(prefix)
    all_data: list[dict] = []
    if not base.exists():
        return all_data
    # If prefix points to a directory, read all files inside
    target = base if base.is_dir() else base.parent
    for fp in sorted(target.iterdir()):
        if _internal_path(fp) or not fp.is_file():
            continue
        try:
            text = fp.read_text(encoding="utf-8").strip()
            for line in text.split("\n"):
                if line:
                    try:
                        all_data.append(json.loads(line))
                    except Exception:
                        pass
        except Exception as e:
            logger.error("Local load_data failed for %s: %s", fp, e)
    return all_data


def _local_save_jsonl(key: str, data: list[dict]) -> None:
    _validate_local_key(key)
    fp = _local_path(key)
    fp.parent.mkdir(parents=True, exist_ok=True)
    body = "\n".join(json.dumps(r, ensure_ascii=False) for r in data)
    with _local_key_lock(key):
        _atomic_write(fp, body.encode("utf-8"))


def _local_save_json(key: str, data: dict) -> None:
    _validate_local_key(key)
    fp = _local_path(key)
    fp.parent.mkdir(parents=True, exist_ok=True)
    with _local_key_lock(key):
        _atomic_write(fp, json.dumps(data, ensure_ascii=False).encode("utf-8"))


def _local_load_json(key: str) -> dict | None:
    """Legacy read: swallows read/decode failures and returns None, just as for absence."""
    if _internal_key(key):
        return None
    fp = _local_path(key)
    try:
        if not fp.exists():
            return None
        return json.loads(fp.read_text(encoding="utf-8"))
    except Exception as e:
        logger.error("Local load_json failed for %s: %s", fp, e)
        return None


def _local_list_objects(prefix: str) -> list[dict]:
    """Legacy listing: pathlib predicates/globbing may suppress filesystem errors."""
    if _internal_key(prefix):
        return []
    base = _local_path(prefix)
    if not base.exists():
        return []
    target = base if base.is_dir() else base.parent
    results = []
    for fp in sorted(target.rglob("*")):
        if not _internal_path(fp) and fp.is_file():
            # Return S3-compatible format: {"Key": "relative/path"}
            rel = str(fp.relative_to(_DATA_DIR))
            results.append({"Key": rel})
    return results


def _local_list_prefixes(prefix: str) -> list[str]:
    """Legacy listing: pathlib predicates may suppress filesystem errors."""
    if _internal_key(prefix):
        return []
    base = _local_path(prefix)
    if not base.exists() or not base.is_dir():
        return []
    prefixes = []
    for d in sorted(base.iterdir()):
        if not _internal_path(d) and d.is_dir():
            rel = str(d.relative_to(_DATA_DIR))
            # Match S3 format: ends with "/"
            prefixes.append(rel + "/")
    return prefixes


def _local_delete_object(key: str) -> None:
    """Legacy delete: exists() may suppress stat errors; unlink failures propagate."""
    fp = _local_path(key)
    with _local_key_lock(key):
        if fp.exists():
            fp.unlink()


# ===========================================================================
# S3 (AWS) implementation — original code
# ===========================================================================

def _init_s3_client():
    """Lazily create the boto3 S3 client (only when actually using S3)."""
    import boto3
    return boto3.client("s3", region_name=settings.s3_region)


# Only create the boto3 client if we are actually using S3
s3 = None if _USE_LOCAL else _init_s3_client()


def _s3_load_data(prefix: str) -> list[dict]:
    """Legacy best-effort read: swallows listing/read and per-line JSON failures; returns partial data."""
    if _internal_key(prefix):
        return []
    all_data: list[dict] = []
    try:
        resp = s3.list_objects_v2(Bucket=settings.s3_bucket, Prefix=prefix)
        for f in resp.get("Contents", []):
            if _internal_key(f["Key"]):
                continue
            body = s3.get_object(Bucket=settings.s3_bucket, Key=f["Key"])["Body"]
            for line in body.read().decode("utf-8").strip().split("\n"):
                if line:
                    try:
                        all_data.append(json.loads(line))
                    except Exception:
                        pass
    except Exception as e:
        logger.error("S3 load_data failed for prefix=%s: %s", prefix, e)
    return all_data


def _s3_save_jsonl(key: str, data: list[dict]) -> None:
    if _internal_key(key):
        raise ValueError(f'S3 storage name is reserved: {key}')
    body = "\n".join(json.dumps(r, ensure_ascii=False) for r in data).encode("utf-8")
    s3.put_object(Bucket=settings.s3_bucket, Key=key, Body=body)


def _s3_save_json(key: str, data: dict) -> None:
    if _internal_key(key):
        raise ValueError(f'S3 storage name is reserved: {key}')
    s3.put_object(
        Bucket=settings.s3_bucket,
        Key=key,
        Body=json.dumps(data, ensure_ascii=False).encode("utf-8"),
    )


def _s3_load_json(key: str) -> dict | None:
    """Legacy read: swallows all get/read/decode failures and returns None, just as for absence."""
    if _internal_key(key):
        return None
    try:
        obj = s3.get_object(Bucket=settings.s3_bucket, Key=key)
        return json.loads(obj["Body"].read().decode("utf-8"))
    except Exception as e:
        logger.error("S3 load_json failed for key=%s: %s", key, e)
        return None


def _s3_list_objects(prefix: str) -> list[dict]:
    """Legacy listing: swallows all listing failures and returns an empty list."""
    if _internal_key(prefix):
        return []
    try:
        resp = s3.list_objects_v2(Bucket=settings.s3_bucket, Prefix=prefix)
        return [item for item in resp.get("Contents", [])
                if not _internal_key(item["Key"])]
    except Exception as e:
        logger.error("S3 list_objects failed for prefix=%s: %s", prefix, e)
        return []


def _s3_list_prefixes(prefix: str) -> list[str]:
    """Legacy listing: swallows all listing failures and returns an empty list."""
    if _internal_key(prefix):
        return []
    try:
        resp = s3.list_objects_v2(
            Bucket=settings.s3_bucket, Prefix=prefix, Delimiter="/"
        )
        return [p["Prefix"] for p in resp.get("CommonPrefixes", [])
                if not _internal_key(p["Prefix"])]
    except Exception as e:
        logger.error("S3 list_prefixes failed for prefix=%s: %s", prefix, e)
        return []


def _s3_delete_object(key: str) -> None:
    if _internal_key(key):
        raise ValueError(f'S3 storage name is reserved: {key}')
    s3.delete_object(Bucket=settings.s3_bucket, Key=key)


# ===========================================================================
# Public API — same signatures regardless of backend
# ===========================================================================

if _USE_LOCAL:
    load_data = _local_load_data
    save_jsonl = _local_save_jsonl
    save_json = _local_save_json
    load_json = _local_load_json
    list_objects = _local_list_objects
    list_prefixes = _local_list_prefixes
    delete_object = _local_delete_object
    logger.info("Storage backend: LOCAL (%s)", _DATA_DIR.resolve())
else:
    load_data = _s3_load_data
    save_jsonl = _s3_save_jsonl
    save_json = _s3_save_json
    load_json = _s3_load_json
    list_objects = _s3_list_objects
    list_prefixes = _s3_list_prefixes
    delete_object = _s3_delete_object
    logger.info("Storage backend: S3 (%s)", settings.s3_bucket)


class StorageConflict(RuntimeError):
    """Version mismatch observed locally or in an S3 request with zero SDK retries.

    This says nothing about earlier caller attempts or concurrent writers.
    Retried S3 condition failures are StorageOutcomeUnknown instead.
    """


class StorageOutcomeUnknown(RuntimeError):
    """A conditional write may have applied; reconcile state before retrying."""


@contextmanager
def _local_key_lock(key: str):
    # Stable lock inode separate from replaceable objects and public listings.
    _validate_local_key(key)
    root = _DATA_DIR.resolve()
    lock_dir = root / '.storage-locks'
    lock_dir.mkdir(parents=True, exist_ok=True)
    name = hashlib.sha256(str(_local_path(key).resolve()).encode()).hexdigest()
    with (lock_dir / name).open('a+b') as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def _atomic_write(path: Path, body: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        mode = stat.S_IMODE(path.stat().st_mode)
    except FileNotFoundError:
        mode = None
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix='.storage-', delete=False) as out:
            temporary = out.name
            out.write(body)
            out.flush()
            if mode is not None:
                os.fchmod(out.fileno(), mode)
            os.fsync(out.fileno())
        os.replace(temporary, path)
        # Replacement has committed. A durability failure cannot undo it and
        # must not present an applied write as a failed mutation to the caller.
        temporary = None
        try:
            directory = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        except OSError:
            logger.warning('Write applied to %s; directory durability not confirmed',
                           path, exc_info=True)
    finally:
        if temporary is not None:
            Path(temporary).unlink(missing_ok=True)


def _local_bytes(key: str) -> bytes | None:
    if _internal_key(key):
        return None
    try:
        return _local_path(key).read_bytes()
    except FileNotFoundError:
        return None


def _version(body: bytes | None) -> str | None:
    return hashlib.sha256(body).hexdigest() if body is not None else None


def load_json_versioned(key: str) -> tuple[dict | None, str | None]:
    """Strict read plus opaque CAS token; (None, None) means absent or reserved.

    Local tokens hash the exact bytes read (no mtime granularity/size collisions).
    S3 tokens are ETags from that same GET. All other failures propagate.
    Stored JSON null/non-objects are invalid, never treated as absence.
    """
    if _USE_LOCAL:
        body = _local_bytes(key)
        if body is None:
            return None, None
        token = _version(body)
    else:
        if _internal_key(key):
            return None, None
        from botocore.exceptions import ClientError
        try:
            obj = s3.get_object(Bucket=settings.s3_bucket, Key=key)
        except ClientError as exc:
            if exc.response['Error']['Code'] == 'NoSuchKey':
                return None, None
            raise
        try:
            body = obj['Body'].read()
        finally:
            obj['Body'].close()
        token = obj['ETag']
    data = json.loads(body)
    if not isinstance(data, dict):
        raise ValueError(f'Expected JSON object: {key}')
    return data, token


def load_json_strict(key: str) -> dict | None:
    """Return None for absent/reserved keys; propagate storage and decoding failures."""
    return load_json_versioned(key)[0]


def list_objects_strict(prefix: str) -> list[dict]:
    """Complete listing; errors propagate rather than masquerading as absence."""
    if not _USE_LOCAL:
        if _internal_key(prefix):
            return []
        result = []
        paginator = s3.get_paginator('list_objects_v2')
        for page in paginator.paginate(Bucket=settings.s3_bucket, Prefix=prefix):
            result.extend(item for item in page.get('Contents', [])
                          if not _internal_key(item['Key']))
        return result
    if _internal_key(prefix):
        return []
    base = _local_path(prefix)
    try:
        mode = base.stat().st_mode
    except FileNotFoundError:
        return []
    target = base if stat.S_ISDIR(mode) else base.parent
    result = []

    def walk(directory):
        for child in sorted(directory.iterdir()):
            if _internal_path(child):
                continue
            mode = child.stat().st_mode
            if stat.S_ISDIR(mode):
                walk(child)
            elif stat.S_ISREG(mode):
                result.append({'Key': str(child.relative_to(_DATA_DIR))})

    walk(target)
    return result


def list_prefixes_strict(prefix: str) -> list[str]:
    """List immediate child prefixes completely; propagate storage errors."""
    if _internal_key(prefix):
        return []
    if not _USE_LOCAL:
        result = []
        paginator = s3.get_paginator('list_objects_v2')
        for page in paginator.paginate(
            Bucket=settings.s3_bucket, Prefix=prefix, Delimiter='/'
        ):
            result.extend(item['Prefix'] for item in page.get('CommonPrefixes', [])
                          if not _internal_key(item['Prefix']))
        return result
    base = _local_path(prefix)
    try:
        mode = base.stat().st_mode
    except FileNotFoundError:
        return []
    if not stat.S_ISDIR(mode):
        return []
    return [str(child.relative_to(_DATA_DIR)) + '/'
            for child in sorted(base.iterdir())
            if not _internal_path(child) and stat.S_ISDIR(child.stat().st_mode)]


def save_json_cas(key: str, data: dict, expected_version: str | None) -> None:
    """Write only if version matches; None means create only if absent.

    StorageConflict reports a local mismatch or an S3 condition failure with
    zero SDK retries. Retried/unknown retry-count condition failures and transport
    failures raise StorageOutcomeUnknown; callers must reconcile before retrying.
    Local directory fsync failure after replace logs a durability warning and
    returns success because the write is already visible (crash durability unknown).
    Legacy save_json remains unconditional. Local mutations share this key lock.
    """
    body = json.dumps(data, ensure_ascii=False).encode('utf-8')
    if _USE_LOCAL:
        with _local_key_lock(key):
            if _version(_local_bytes(key)) != expected_version:
                raise StorageConflict(f'Object changed: {key}')
            _atomic_write(_local_path(key), body)
        return
    if _internal_key(key):
        raise ValueError(f'S3 storage name is reserved: {key}')
    from botocore.exceptions import BotoCoreError, ClientError
    condition = {'IfNoneMatch': '*'} if expected_version is None else {'IfMatch': expected_version}
    try:
        s3.put_object(Bucket=settings.s3_bucket, Key=key, Body=body, **condition)
    except ClientError as exc:
        code = exc.response['Error']['Code']
        if (code in {'PreconditionFailed', 'ConditionalRequestConflict'}
                or (expected_version is not None and code == 'NoSuchKey')):
            retries = exc.response.get('ResponseMetadata', {}).get('RetryAttempts')
            if retries == 0:
                raise StorageConflict(f'Object changed: {key}') from exc
            raise StorageOutcomeUnknown(f'Conditional write outcome unknown: {key}') from exc
        if exc.response.get('ResponseMetadata', {}).get('RetryAttempts') != 0:
            raise StorageOutcomeUnknown(f'Write outcome unknown: {key}') from exc
        raise
    except BotoCoreError as exc:
        raise StorageOutcomeUnknown(f'Write outcome unknown: {key}') from exc
