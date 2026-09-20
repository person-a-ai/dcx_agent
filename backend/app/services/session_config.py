"""Single HTTP-to-service configuration boundary.

Legacy sessions can read saved artifacts, but cannot start computations without
an original pin (409 / start a new session). Never create or backfill a snapshot.
Services receive values only; background jobs capture them before scheduling.
combo_rarity_threshold is deliberately unused: no scoring rule consumes it yet.
"""
from dataclasses import dataclass
from collections.abc import Mapping
from fastapi import HTTPException, Request
from app.services.registry import for_session, MissingSnapshot


@dataclass(frozen=True)
class Prompts:
    items: Mapping

    def render(self, name, **variables):
        item = self.items[name]
        if set(variables) != set(item['variables']):
            raise ValueError(f'Caller variables differ for {name}')
        return item['template'].format(**variables)


@dataclass(frozen=True)
class SessionConfig:
    snapshot: Mapping

    def values(self, *names):
        return {name: self.snapshot['constants'][name]['value'] for name in names}

    @property
    def quality(self):
        return self.values('alpha_known_penalty', 'beta_rarity_bonus')

    @property
    def evidence(self):
        return {**self.quality, **self.values('coverage_min')}

    @property
    def clustering(self):
        return self.values('k_scan_range', 'edge_percentile')

    @property
    def training(self):
        return self.values('alpha')

    @property
    def insight(self):
        return self.values('lexical_overlap_min')

    @property
    def cam(self):
        return {**self.values('lexical_overlap_min', 'speculation_max', 'satisfaction_min_n'),
                'prompts': self.prompts}

    @property
    def opportunities(self):
        return self.values('satisfaction_min_n')

    @property
    def prompts(self):
        return Prompts(self.snapshot['prompts'])


def session_config(sid):
    try:
        return SessionConfig(for_session(sid))
    except MissingSnapshot as exc:
        raise HTTPException(409, str(exc)) from exc


def reject_overrides(*names):
    async def reject(request: Request):
        body = await request.json() if await request.body() else {}
        for name in names:
            if name in request.query_params or isinstance(body, dict) and name in body:
                raise HTTPException(422, f'{name} is fixed by the session snapshot')
    return reject
