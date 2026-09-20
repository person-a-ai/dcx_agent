# Registry prompt sources (T12a)

`initial.json` contains the initial prompt set. The five inspected modules contain
10 prompt assignments/fragments: keywords 3, chat 2, text 3 and CAM 2.
`services/claude.py` is only the transport wrapper; it has no prompt text.
The existing call sites remain untouched. `runtime_wired: false` exposes this
explicitly. The seven inline f-strings are `read_only: true` until T12b converts
their callers. CAM and the static classification suffix can be edited in the
registry, but these edits do not affect the existing call sites yet.

Templates use Python `str.format_map`, with literal braces escaped. `bindings`
documents source expressions for T12b and the parity test; production must never
evaluate those expressions. Callers must build the named values explicitly.
Variable lint accepts only the declared variable names, requires all of them and
rejects attribute/index access, conversions, format specs and malformed braces.
The parity test evaluates checked-in AST expressions only and compares the full
rendered strings (including whitespace and JSON braces), with empty and populated
inputs. These are fragments: `text.item` repeats for each batch item and
`cam.retry` is appended after a validation failure.

## API and consumption

- `GET /api/admin/{constants,prompts}` returns `{version, items}`.
- `PUT /api/admin/{constants,prompts}` takes
  `{"actor": "optional self-reported identifier", "updates": {"entry": "new value"}}`.
  Omitted actor is logged as null. Entire batches validate before any write.
  Successful PUTs increment the affected collection version, even for a no-op.
  Metadata/provisional flags are read-only in this round; PUT values only.
- `GET /api/session/{sid}/registry` returns that session's snapshot; absent or
  unreadable snapshots return 409 and require a new session, never current values.
- `registry.start_session(sid)` must run **before the first session save**.
  It writes `sessions/{sid}/registry.json`, including the complete prompt set,
  constants, their metadata, versions and UTC creation time. Repeated starts
  preserve an existing snapshot. Existing session artifacts without a readable
  snapshot prevent initialization. `sessions.py` integration is deferred to the
  controller/T12b; the current application does not automatically pin sessions.
- `registry.for_session(sid)` returns recursively immutable mappings/tuples.
  No lazy initialization, overwrite or public snapshot mutation API exists.
- The integration test's non-admin analysis endpoint consumes this API and passes
  `lexical_overlap_min` into the existing `cam.grade_cell` implementation. An
  admin edit changes the next session's grade while preserving the old one.

## Constant representation and constraints

All 10 design constants retain their specified values and `provisional: true`.
`k_scan_range` is `{min: 3, max: 14}`, inclusive integer endpoints, minimum 2,
with min <= max. `coverage_min` is `{required: 4, total: 6}`; required is an integer
1..6 and total is fixed at 6 (the domain has six experience dimensions). Consumers
that need the existing fraction must divide required by total. `edge_percentile`
is a number 0..100, so P90 is 90. Alpha is strictly between 0 and 1; the other
fractional thresholds/weights are 0..1. `satisfaction_min_n` is a positive integer.
These are structural validation bounds, not claims of empirically optimal values.

## Storage limitations

All reads/writes use `app.services.s3`. The current state is `admin/registry.json`;
audits are `admin/audit/{UTC timestamp}_{unique suffix}.jsonl`. Each audit records
actor, timestamp, resource, versions and per-entry before/after values.
Audit intents precede activation and are never deleted on a failed or ambiguous
state write. State stores `applied_audits` in the same CAS write as the values;
that membership confirms application after the writer finishes. An intent alone
does not confirm activation. Validation failures write nothing. Strict JSON reads
and complete strict object listings propagate errors rather than initialize an
empty registry on an outage. The legacy `load_data` JSONL reader still skips bad
lines and may return partial data; it is not a strict loader.

Local CAS uses a content hash and a per-key cross-process file lock. Locks live
inside the data root at `.storage-locks/`, so the parent mount need not be writable.
On both local and S3 backends, every key component beginning `.storage-` is
reserved: mutations (including CAS and delete) reject it, and all data/JSON reads
and object/prefix listings hide it, including strict variants such as
`list_prefixes_strict` and abandoned temporary files. Out-of-band producers must
obey this reservation too; pre-existing artifacts using it become hidden.
Temporary writes stay in the destination directory for atomic replacement.
Existing permission bits are copied with `os.fchmod`, matching `save_records` in
`scripts/migrate_doc_id.py`; new files retain the temporary file's private mode.
After replace, directory open/fsync/close errors log a durability warning and
return success: the new value is already visible and reporting ordinary failure
would invite an unsafe retry. Persistence across a machine crash is then unknown.
File fsync or replace failures before application still propagate.

S3 CAS uses ETag conditions. Only condition failures with SDK `RetryAttempts == 0`
are `StorageConflict`. A condition failure after retries (or with missing retry
metadata) is `StorageOutcomeUnknown`: an earlier PUT may have applied before its
response was lost. Transport/SDK errors and other failed responses with uncertain
retry history also use that exception, preserving the original cause. Keeping SDK
retries avoids changing the shared client's behavior; classification conservatively
requires callers to reconcile unknown outcomes instead of assuming no write.
No multi-key transaction is provided. Conflict-to-HTTP-409 mapping remains for the
API round; no new API mapping is supplied here.

Deployment must stop every old worker before enabling this format and locking
protocol (including workers using the previous sibling lock directory). An old
worker can overwrite new edits/audit IDs, and old code may reject `applied_audits`.
Code-only rollback is unsafe; rollback needs a coordinated state/worker procedure.
Orphan intents and temporary files may remain on disk, per-key lock files accumulate,
and `applied_audits` grows with edit history. Cleanup and compaction require separate
coordination; removing active lock files can break mutual exclusion.
