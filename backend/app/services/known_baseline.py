"""Small session baselines persisted through the existing storage abstraction."""
import base64
from dataclasses import dataclass
import hashlib
import json

import numpy as np

from app.services import s3


def _declaration(insights: list[dict]) -> list[dict]:
    if not isinstance(insights, list):
        raise ValueError('Invalid known insight declaration')
    result = []
    for item in insights:
        identifier, text = item['id'], item['text']
        # Identifier hygiene and downstream key/URL safety, independent of Pinecone.
        if (not isinstance(identifier, str) or not 1 <= len(identifier) <= 512
                or not identifier.isascii() or '\x00' in identifier
                or not isinstance(text, str) or not text.strip()):
            raise ValueError('Invalid known insight declaration')
        result.append({'id': identifier, 'text': text})
    if len({item['id'] for item in result}) != len(result):
        raise ValueError('Duplicate known insight IDs')
    return result


def declaration_fingerprint(insights: list[dict]) -> str:
    """SHA-256 of canonical UTF-8 id/text JSON; declaration order is immaterial."""
    canonical = sorted(_declaration(insights), key=lambda item: item['id'])
    return hashlib.sha256(json.dumps(canonical, ensure_ascii=False, sort_keys=True,
                                     separators=(',', ':')).encode('utf-8')).hexdigest()


def _key(sid: str) -> str:
    return f'sessions/{sid}/known_baseline.json'


def _payload_integrity(insights: list[dict], dtype: str, shape: list[int], raw: bytes) -> str:
    """Bind ordered id/text rows and array format to the exact C-order bytes."""
    header = json.dumps({'insights': _declaration(insights), 'dtype': dtype, 'shape': shape},
                        ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode('utf-8')
    return hashlib.sha256(len(header).to_bytes(8, 'big') + header + raw).hexdigest()


def _matrix(vectors, count: int) -> np.ndarray:
    matrix = np.asarray(vectors, dtype='<f4')
    if count == 0 and matrix.size == 0:
        return np.empty((0, 0), dtype='<f4')
    if (matrix.ndim != 2 or matrix.shape[0] != count or matrix.shape[1] == 0
            or not np.isfinite(matrix).all()
            or np.any(np.linalg.norm(matrix.astype(np.float64), axis=1) == 0)):
        raise ValueError('Invalid known baseline vectors')
    return matrix


def save_known_baseline(sid: str, insights: list[dict], vectors) -> None:
    declaration = _declaration(insights)
    matrix = _matrix(vectors, len(declaration))
    shape = list(matrix.shape)
    raw = matrix.tobytes(order='C')
    s3.save_json(_key(sid), {
        'version': 1, 'dtype': '<f4', 'shape': shape,
        'insights': declaration, 'fingerprint': declaration_fingerprint(declaration),
        'integrity': _payload_integrity(declaration, '<f4', shape, raw),
        'vectors': base64.b64encode(raw).decode('ascii'),
    })


@dataclass(frozen=True)
class KnownBaseline:
    """Batch snapshot. Reload at the start of each job to check session freshness."""
    vectors: np.ndarray
    unit_vectors: np.ndarray


def load_known_baseline(sid: str) -> KnownBaseline:
    """Read artifact and current declaration once; reject stale/missing state."""
    session = s3.load_json(f'sessions/{sid}/session.json')
    if session is None or 'known_insights' not in session:
        raise ValueError('Known insight declaration unavailable')
    artifact = s3.load_json(_key(sid))
    if artifact is None:
        raise ValueError('Known baseline artifact missing or unreadable')
    if 'integrity' not in artifact:
        raise ValueError('Known baseline integrity missing; rerun STEP 05')
    if (artifact.get('fingerprint') != declaration_fingerprint(session['known_insights'])
            or artifact.get('fingerprint') != declaration_fingerprint(artifact['insights'])):
        raise ValueError('Known baseline fingerprint mismatch; rerun STEP 05')
    raw = base64.b64decode(artifact['vectors'], validate=True)
    if artifact['integrity'] != _payload_integrity(
            artifact['insights'], artifact['dtype'], artifact['shape'], raw):
        raise ValueError('Known baseline integrity mismatch; rerun STEP 05')
    if artifact.get('version') != 1 or artifact.get('dtype') != '<f4':
        raise ValueError('Unsupported known baseline artifact format')
    shape = artifact['shape']
    if (not isinstance(shape, list) or len(shape) != 2
            or any(type(n) is not int or n < 0 for n in shape)
            or shape[0] != len(artifact['insights'])
            or (shape[0] == 0 and shape != [0, 0])):
        raise ValueError('Invalid known baseline artifact shape')
    vectors = _matrix(np.frombuffer(raw, dtype='<f4').reshape(shape), shape[0])
    units = vectors.astype(np.float64)
    if len(units):
        units /= np.linalg.norm(units, axis=1, keepdims=True)
    vectors.setflags(write=False)
    units.setflags(write=False)
    return KnownBaseline(vectors, units)


def similarity_to_known(doc_vector: list[float], baseline: KnownBaseline) -> float:
    """Pure in-process cosine calculation against a previously loaded snapshot."""
    vector = np.asarray(doc_vector, dtype=np.float64)
    if vector.ndim != 1 or vector.size == 0 or not np.isfinite(vector).all():
        raise ValueError('Invalid document vector')
    if not len(baseline.vectors):
        return 0.0
    if vector.shape != (baseline.vectors.shape[1],):
        raise ValueError('Invalid document vector')
    # Scale first to avoid overflow for large, finite input coordinates.
    scale = np.max(np.abs(vector))
    if scale == 0:
        return 0.0
    vector = vector / scale
    vector /= np.linalg.norm(vector)
    return float(np.clip(np.max(baseline.unit_vectors @ vector), 0., 1.))


def max_sim_to_known(doc_vector: list[float], sid: str) -> float:
    """Freshness-checked convenience API; batches should load once and calculate."""
    return similarity_to_known(doc_vector, load_known_baseline(sid))
