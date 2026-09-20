"""The single session-body write protocol.

Every writer must read an observation and commit it here. Creation is opt-in
and pins the registry first; updates never turn absence into creation. The exact
opaque token from the strict read is used by CAS, without a check/write gap.
DELETE retains the snapshot reservation. Tokens do not identify lifecycles (ABA).
"""
from dataclasses import dataclass

from app.services import s3
from app.services.registry import start_session


@dataclass(frozen=True)
class Observation:
    sid: str
    data: dict | None
    version: str | None

    @property
    def key(self):
        return f"sessions/{self.sid}/session.json"


def read(sid: str, *, require_existing: bool = False) -> Observation:
    data, version = s3.load_json_versioned(f"sessions/{sid}/session.json")
    if require_existing and data is None:
        raise FileNotFoundError(f"Session not found: {sid}")
    return Observation(sid, data, version)


def commit(observed: Observation, data: dict, *, allow_create: bool = False) -> None:
    if observed.data is None:
        if not allow_create:
            raise FileNotFoundError(f"Session not found: {observed.sid}")
        start_session(observed.sid)
    s3.save_json_cas(observed.key, data, observed.version)


def delete(sid: str) -> None:
    # Keep the snapshot reservation so an in-flight new save stays pinned
    # if DELETE runs between snapshot publication and body creation.
    # Recreating this SID intentionally inherits its original settings.
    s3.delete_object(f"sessions/{sid}/session.json")
