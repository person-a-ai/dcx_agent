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
Audit writes precede activation; failed validation writes nothing. Failed state
writes trigger best-effort audit cleanup. The existing store has no transactions
or conditional writes: process crashes can leave orphan audits, ambiguous write
failures can leave state/audit disagreement, and multi-process writers are not
serialized. The registry lock only serializes threads in one process; deployment
must use one writer until the controller provides cross-process coordination.
Also, existing storage reads swallow errors: a listed but unreadable registry is
rejected, but simultaneous load/list failures cannot be distinguished from a
fresh store. These limitations require storage-layer work outside T12a ownership.
