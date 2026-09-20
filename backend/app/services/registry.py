"""Versioned configuration using the existing s3 storage abstraction.

The save-session route passes its initial body to start_session. Its create-only
body write arbitrates first-save ownership before publishing the captured snapshot.
T12b must consume for_session(sid). Existing sessions cannot be silently assigned today's config.
Snapshots are separate session sidecars so ordinary session saves cannot replace
configuration. No snapshot update/delete operation is exposed.

CAS protects edits across processes. Write-ahead audit intents are never deleted.
State carries applied audit IDs atomically with values, including prior IDs, so an
ambiguous write can be reconciled even after later edits. No multi-key transaction.
"""
from copy import deepcopy
from datetime import datetime, timezone
import json
import math
from pathlib import Path
import re
from string import Formatter
from threading import RLock
from types import MappingProxyType
from uuid import uuid4

from app.services import s3

_STATE_KEY = 'admin/registry.json'
_LOCK = RLock()
_PROVISIONAL_MEANING = '잠정은 기본값이 아니라 실측으로 정해질 값이라는 뜻입니다.'


class MissingSnapshot(ValueError):
    """Start a new session; never substitute current config for a legacy session."""


def _constant(value, step, description, kind, bounds):
    return dict(value=value, step=step, description=description, type=kind,
                range=bounds, provisional=True, provisional_meaning=_PROVISIONAL_MEANING)


def _defaults():
    unit = {'min': 0, 'max': 1}
    constants = {
        'alpha': _constant(.03, '06', '목표 오류율', 'number',
                           {'min': 0, 'max': 1, 'exclusive_min': True, 'exclusive_max': True}),
        'k_scan_range': _constant({'min': 3, 'max': 14}, '07', '실루엣 k 탐색 범위 (양 끝 포함)',
                                  'integer_range', {'min': 2, 'max': None, 'constraint': 'min <= max'}),
        'edge_percentile': _constant(90, '07', 'Edge 밴드 경계 백분위 (P90 = 90)', 'number', {'min': 0, 'max': 100}),
        'combo_rarity_threshold': _constant(.60, '07', '희소 조합 판정 하한', 'number', unit),
        'alpha_known_penalty': _constant(.50, '09', '아는 이야기 감점 계수', 'number', unit),
        'beta_rarity_bonus': _constant(.30, '09', '희소 조합 가점 계수', 'number', unit),
        'coverage_min': _constant({'required': 4, 'total': 6}, '09', '6개 경험차원 중 최소 충족 개수',
                                 'coverage', {'required': {'min': 1, 'max': 6}, 'total': {'min': 6, 'max': 6}}),
        'lexical_overlap_min': _constant(.40, '10', '관측 판정 어휘중첩 하한', 'number', unit),
        'speculation_max': _constant(.30, '10', '추측 비율 상한', 'number', unit),
        'satisfaction_min_n': _constant(20, '10-B', 'Satisfaction 산출 최소 표본 수', 'integer', {'min': 1, 'max': None}),
    }
    prompts = json.loads((Path(__file__).parents[1] / 'prompts' / 'initial.json').read_text(encoding='utf-8'))
    return {'constants': {'version': 1, 'items': constants}, 'prompts': {'version': 1, 'items': prompts}}


def _freeze(value):
    if isinstance(value, dict):
        return MappingProxyType({k: _freeze(v) for k, v in value.items()})
    if isinstance(value, list):
        return tuple(_freeze(v) for v in value)
    return value


def _number(value, bounds, integer=False):
    if type(value) not in ((int,) if integer else (int, float)):
        raise ValueError('Expected integer' if integer else 'Expected finite number')
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError('Expected finite number')
    lo, hi = bounds['min'], bounds['max']
    if value < lo or (bounds.get('exclusive_min') and value == lo):
        raise ValueError('Value below valid range')
    if hi is not None and (value > hi or (bounds.get('exclusive_max') and value == hi)):
        raise ValueError('Value above valid range')


def _validate_constant(item, value):
    kind, bounds = item['type'], item['range']
    if kind in ('number', 'integer'):
        _number(value, bounds, kind == 'integer')
    elif kind == 'integer_range':
        if not isinstance(value, dict) or set(value) != {'min', 'max'}:
            raise ValueError('Expected {min, max}')
        for v in value.values():
            _number(v, bounds, True)
        if value['min'] > value['max']:
            raise ValueError('min must not exceed max')
    else:
        if not isinstance(value, dict) or set(value) != {'required', 'total'}:
            raise ValueError('Expected {required, total}')
        for key in value:
            _number(value[key], bounds[key], True)


def _validate_prompt(item, value):
    if item['read_only']:
        raise ValueError('Inline f-string is read-only until T12b migrates its caller')
    if not isinstance(value, str) or not value.strip() or len(value) > 100000:
        raise ValueError('Expected nonempty prompt of at most 100000 characters')
    fields = set()
    for _, field, spec, conversion in Formatter().parse(value):
        if field is None:
            continue
        if field not in item['variables'] or spec or conversion:
            raise ValueError(f'Unsupported prompt variable or format: {field}')
        fields.add(field)
    if fields != set(item['variables']):
        raise ValueError('Prompt must retain all caller variables')


def _session_key(sid):
    if not isinstance(sid, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', sid):
        raise ValueError('Invalid session id')
    return f'sessions/{sid}/registry.json'


class Registry:
    def _state_versioned(self):
        state, version = s3.load_json_versioned(_STATE_KEY)
        if state is None:
            return _defaults(), version
        if set(state) not in ({'constants', 'prompts'}, {'constants', 'prompts', 'applied_audits'}):
            raise RuntimeError('Invalid stored registry')
        if 'applied_audits' in state and (
            not isinstance(state['applied_audits'], list)
            or not all(isinstance(key, str) for key in state['applied_audits'])
        ):
            raise RuntimeError('Invalid audit history')
        # Supply the API explanation for pre-existing registries as well, without
        # a migration write/version bump or changing any pinned session sidecar.
        for item in state['constants']['items'].values():
            if item.get('provisional'):
                item['provisional_meaning'] = _PROVISIONAL_MEANING
        return state, version

    def _state(self):
        return self._state_versioned()[0]

    def constants(self):
        with _LOCK:
            return deepcopy(self._state()['constants'])

    def prompts(self):
        with _LOCK:
            return deepcopy(self._state()['prompts'])

    def edit(self, resource, updates, actor=None):
        if resource not in {'constants', 'prompts'}:
            raise ValueError('Unknown registry resource')
        if not isinstance(updates, dict) or not updates:
            raise ValueError('updates must be a nonempty object')
        if actor is not None and (not isinstance(actor, str) or not actor.strip() or len(actor) > 200):
            raise ValueError('actor must be a nonempty identifier or null')
        with _LOCK:
            state, version = self._state_versioned()
            previous = deepcopy(state)
            collection = state[resource]
            field = 'value' if resource == 'constants' else 'template'
            validate = _validate_constant if resource == 'constants' else _validate_prompt
            changes = {}
            for name, value in updates.items():
                if name not in collection['items']:
                    raise ValueError(f'Unknown {resource} entry: {name}')
                item = collection['items'][name]
                validate(item, value)
                changes[name] = {'before': deepcopy(item[field]), 'after': deepcopy(value)}
                item[field] = deepcopy(value)
            collection['version'] += 1
            now = datetime.now(timezone.utc)
            audit_key = f"admin/audit/{now.strftime('%Y%m%dT%H%M%S%fZ')}_{uuid4().hex}.jsonl"
            event = dict(audit_id=audit_key, status='intent', actor=actor, timestamp=now.isoformat(), resource=resource,
                         before_version=previous[resource]['version'],
                         after_version=collection['version'], changes=changes)
            # Persist intent BEFORE activation. Never delete it on any failure:
            # a failed PUT response cannot tell us whether the state was applied.
            # Membership in applied_audits is authoritative after the writer ends;
            # an absent ID during an in-flight/unknown request is still pending.
            s3.save_jsonl(audit_key, [event])
            state.setdefault('applied_audits', []).append(audit_key)
            s3.save_json_cas(_STATE_KEY, state, version)
            return deepcopy(collection)

    def start_session(self, sid, initial_body=None):
        """Idempotently pin a NEW session at its first session.json creation.

        Refuse legacy sessions. No first-use lazy pinning, migration or rebind.
        Direct callers reserve an empty body. If publication fails after body
        creation (including process death), leave it unpinned; never reread live
        settings to repair it. An already-running owner may publish only the
        configuration captured at request entry, before any absence checks.
        """
        key = _session_key(sid)
        # Capture before storage checks or waiting for another local request.
        # DELETE may remove the body while this request is delayed (ABA), but
        # cannot erase this independent observation or replace it with edits
        # made after another worker's body-only save.
        capture_error = None
        try:
            state = deepcopy(self._state())
        except Exception as exc:
            # An existing pin remains usable during a live-registry outage.
            # A new session must fail closed; never retry capture after checks.
            capture_error = exc
        with _LOCK:
            existing = s3.load_json_strict(key)
            if existing is not None:
                return _freeze(existing)
            if s3.list_objects_strict(f'sessions/{sid}/'):
                raise MissingSnapshot('Session already exists without a readable snapshot; start a new session')
            if capture_error is not None:
                raise capture_error
            snapshot = dict(sid=sid, created_at=datetime.now(timezone.utc).isoformat(),
                            prompt_set=state['prompts']['version'],
                            constants_version=state['constants']['version'],
                            constants=state['constants']['items'], prompts=state['prompts']['items'])
            # While present, the body key arbitrates first-save ownership,
            # including the route's body-only fallback on storage failure.
            # Sidecar absence alone cannot arbitrate that race. Only the body
            # create's winner may publish the config captured at request entry.
            # A failed/ambiguous create is never retried with current config.
            try:
                s3.save_json_cas(f'sessions/{sid}/session.json',
                                 {} if initial_body is None else initial_body, None)
            except s3.StorageConflict:
                winner = s3.load_json_strict(key)
                if winner is None:
                    raise MissingSnapshot('Session already started without a readable snapshot')
                return _freeze(winner)
            try:
                s3.save_json_cas(key, snapshot, None)
            except s3.StorageConflict:
                winner = s3.load_json_strict(key)
                if winner is None:
                    raise
                return _freeze(winner)
            return _freeze(snapshot)

    def for_session(self, sid):
        """Read immutable configuration; missing snapshots never use live values."""
        with _LOCK:
            snapshot = s3.load_json(_session_key(sid))
            if snapshot is None:
                raise MissingSnapshot('Session has no readable registry snapshot; start a new session')
            return _freeze(snapshot)


registry = Registry()
start_session = registry.start_session
for_session = registry.for_session
